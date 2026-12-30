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
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import weakref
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

log = logging.getLogger("livekit.plugins.lingospeak")

# Helper exit collection bounds. Ending a helper waits briefly for the
# graceful shutdown first, then terminates, then kills; a process that
# still has not exited after the kill wait is handed to a daemon reaper
# thread (see `_collect_helper`) so collection is guaranteed without
# delaying the caller. The exit code is logged once per helper process.
_CLOSE_SHUTDOWN_SELECT_S = 0.5
_CLOSE_GRACEFUL_WAIT_S = 2.0
_CLOSE_TERMINATE_WAIT_S = 1.0
_CLOSE_KILL_WAIT_S = 2.0
_HELPER_REAPER_NAME = "lingospeak-helper-reaper"
_reap_log_lock = threading.Lock()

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

# What the system loader prints when its C or C++ runtime is older than the helper needs.
_SYSTEM_TOO_OLD_RE = re.compile(r"version `(?:GLIBC|GLIBCXX|CXXABI)_[\d.]+' not found")
# The one statement of the oldest supported Linux; the READMEs are tested against it.
OLDEST_LINUX = "Ubuntu 24.04 or Debian 13 and newer"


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

FLAG_SPEECH = 1
FLAG_ENDS_REPLY = 2
FLAG_IDLE = 4

_FRAME_HEADER = struct.Struct("<IIIIB")
_HEADER = struct.Struct("<BI")

MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class EngineError(RuntimeError):
    """The helper reported an engine failure, or died while a command was in flight."""


class _IoTimeout(EngineError):
    """An io deadline expired. The message names the phase and the actual bound."""


DEFAULT_IO_TIMEOUT = 10.0

# Same-call helper restarts. When the helper process dies (exit, EOF,
# a stopped process, or an io deadline), the engine starts a fresh
# helper with the same arguments and retries the interrupted operation
# on it, so the call survives a helper crash: audio fed after the
# restart reaches the new helper, and only audio already inside the
# dead helper is lost. The budget is a window, not a total: at most
# this many restarts within any `RESTART_WINDOW_S` second window per
# engine (one engine serves one call). A death after the window has
# passed still restarts, while three deaths inside one minute —
# a helper that keeps dying at once — exhaust the budget: the third
# death raises EngineError exactly as before and the generator's
# fatal path then ends the call.
MAX_HELPER_RESTARTS = 2
RESTART_WINDOW_S = 60.0
# A restarted helper must report ready within this bound (and within
# the configured startup timeout), so a helper that never comes up
# fails the restart fast instead of holding the call.
RESTART_READY_TIMEOUT = 10.0
# Select slices in the io loops are capped at this interval so a
# helper that exited or stopped (SIGSTOP) is noticed within one slice
# instead of at the full io deadline.
_LIVE_CHECK_INTERVAL_S = 0.25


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


def _proc_is_stopped(proc: subprocess.Popen | None) -> bool:
    """True when `proc` sits in SIGSTOP state (Linux /proc)."""
    pid = getattr(proc, "pid", None)
    if pid is None:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    try:
        state = stat.rsplit(b")", 1)[1].split()[0]
    except (IndexError, ValueError):
        return False
    return state == b"T"


def _log_helper_exit_once(proc: subprocess.Popen) -> None:
    """Logs the helper exit code once, after the process has been reaped."""
    if proc.returncode is None:
        return
    with _reap_log_lock:
        if getattr(proc, "_lingospeak_exit_logged", False):
            return
        proc._lingospeak_exit_logged = True  # type: ignore[attr-defined]
    log.info("lingospeak helper exited (exit %s)", proc.returncode)


def _start_helper_reaper(proc: subprocess.Popen) -> None:
    """Hands an unreaped helper to a daemon thread that waits for it.

    Used when the bounded kill wait expires: the caller never waits
    longer, but the process is still collected (never a zombie) and
    its exit code logged once when it does exit.
    """
    with _reap_log_lock:
        if getattr(proc, "_lingospeak_reaper_started", False):
            return
        proc._lingospeak_reaper_started = True  # type: ignore[attr-defined]

    def _reap() -> None:
        try:
            proc.wait()
        except OSError:
            pass
        _log_helper_exit_once(proc)

    threading.Thread(target=_reap, name=_HELPER_REAPER_NAME, daemon=True).start()


def _wait_helper(proc: subprocess.Popen, timeout: float) -> None:
    try:
        proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _signal_helper(proc: subprocess.Popen, how: str) -> None:
    try:
        getattr(proc, how)()
    except OSError:
        pass


def _collect_helper(
    proc: subprocess.Popen, *, graceful: bool, state_supported: bool = False
) -> None:
    """Ends one helper process and reaps it, under bounded waits.

    Graceful collection writes the shutdown command, waits briefly,
    then terminates, then kills. Immediate collection (restart,
    abandoned engine, failed start) kills outright: the process is
    dead, stopped or desynced, and a stopped process would not act
    on SIGTERM. A helper still unreaped after the kill wait goes to
    a daemon reaper thread instead of delaying the caller. The exit
    code is logged once, here or in the reaper.
    """
    if proc.poll() is None and graceful:
        if _proc_is_stopped(proc):
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except OSError:
                pass
        try:
            assert proc.stdin is not None
            fd = proc.stdin.fileno()
            _, writable, _ = select.select([], [fd], [], _CLOSE_SHUTDOWN_SELECT_S)
            if writable:
                kind = CMD_SHUTDOWN if state_supported else CMD_STATE
                os.write(fd, _HEADER.pack(kind, 0))
        except (BrokenPipeError, OSError, ValueError):
            pass
        _wait_helper(proc, _CLOSE_GRACEFUL_WAIT_S)
    if proc.poll() is None and graceful:
        _signal_helper(proc, "terminate")
        _wait_helper(proc, _CLOSE_TERMINATE_WAIT_S)
    if proc.poll() is None:
        _signal_helper(proc, "kill")
        _wait_helper(proc, _CLOSE_KILL_WAIT_S)
    if proc.poll() is None:
        _start_helper_reaper(proc)
    else:
        _log_helper_exit_once(proc)


def _close_helper_streams(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _close_abandoned_helper(proc: subprocess.Popen, thread: threading.Thread | None) -> None:
    """`weakref.finalize` callback for an engine dropped without `close()`.

    The callback receives only the process and thread, never the
    engine, so it cannot keep the engine alive; when it runs, the
    helper is killed and collected and its pipes closed instead of
    leaking a running process, a thread and three fds per session.
    """
    try:
        _collect_helper(proc, graceful=False)
    finally:
        _close_helper_streams(proc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)


def _drain_helper_stderr(proc: subprocess.Popen, lines: deque, engine_ref) -> None:
    """Forwards helper stderr lines into `lines` and the plugin log.

    Holds no strong reference to the engine (only `engine_ref`), so
    an engine abandoned without `close()` can be collected and its
    finalize callback can end the helper; the drain then sees EOF
    and exits. Lines arriving after the engine is gone still land
    in the deque.
    """
    assert proc.stderr is not None
    try:
        for line in proc.stderr:
            text = line.decode("utf-8", "replace").strip()
            lines.append(text)
            if text:
                engine = engine_ref()
                if engine is not None:
                    engine._log_helper_stderr_line(text)
    except (OSError, ValueError):
        # The stream was closed under this thread (restart or
        # engine close); the drain simply ends.
        return


class SubprocessEngine:
    """Owns one helper process. Every operation is serialized on one lock.

    The helper is the only thread that touches the renderer, which is exactly the
    confinement the cooperative engine wants: the Python side may call feed, flush,
    interrupt and pump from different threads (the generator serializes them onto one
    executor thread), and each call is a short pipe write or one bounded batch read.
    """

    _broken: bool = False
    _closed = False
    _io_timeout: float = DEFAULT_IO_TIMEOUT
    # Serializes close() so the collect ladder and exit-code log run
    # once even under concurrent closes; a real instance shadows this
    # shared default in __init__.
    _close_lock: threading.Lock = threading.Lock()
    # Restart counters as class defaults so an engine assembled
    # without __init__ (test doubles) reads sane zeros; a real
    # instance shadows them in __init__ and _restart_locked.
    _restarts = 0
    _death_times: deque[float] | None = None
    _generation_base = 0
    _frames_handed_out = 0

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

        If the helper dies later, mid-call, a fresh helper is started
        in its place (see `MAX_HELPER_RESTARTS`) instead of failing
        the call at once.
        """
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closed = False
        self._io_timeout = io_timeout
        self._startup_timeout = startup_timeout
        self._broken = False
        self.helper_version: str | None = None
        self._state_supported = False
        self._warned_legacy_state = False
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._stderr_log_window_start = time.monotonic()
        self._stderr_log_count = 0
        self._stderr_log_suppressed = 0
        self._restarts = 0
        self._death_times = deque()
        # Handed-out frame serials are the caller's, counted across
        # helper generations by the generator; `_generation_base` is
        # how many the previous helpers handed out, so a presented
        # serial can be translated into the current helper's count.
        self._generation_base = 0
        self._frames_handed_out = 0
        self._binary = binary
        self._proc: subprocess.Popen
        args = [str(binary), "--package", str(package)]
        if encoder_resource is not None:
            args += ["--encoder-resource", str(encoder_resource)]
        self._spawn_args = args
        try:
            self._spawn(startup_timeout)
        except EngineError as e:
            # Closed stdout can be seen before stderr is drained; let the drain
            # finish before close() closes the stream under it.
            thread = getattr(self, "_stderr_thread", None)
            if thread is not None:
                thread.join(timeout=2)
            self.close()
            if _SYSTEM_TOO_OLD_RE.search("\n".join(self._stderr_lines)):
                raise EngineError(
                    "the helper cannot start because this system is too old for it: "
                    f"use {OLDEST_LINUX}"
                ) from None
            raise e
        except BaseException:
            self.close()
            raise
        self._arm_abandon_finalizer()

    def _spawn(self, ready_timeout: float) -> None:
        """Starts one helper process and waits for its ready message."""
        try:
            proc = subprocess.Popen(
                self._spawn_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as e:
            raise EngineError(
                f"cannot start the helper binary {self._binary}: {e}"
            ) from e
        self._proc = proc
        self._stderr_thread = threading.Thread(
            target=_drain_helper_stderr,
            args=(proc, self._stderr_lines, weakref.ref(self)),
            name="lingospeak-helper-stderr",
            daemon=True,
        )
        self._stderr_thread.start()
        try:
            self._await_ready(ready_timeout)
        except BaseException:
            _collect_helper(proc, graceful=False)
            _close_helper_streams(proc)
            raise

    def _arm_abandon_finalizer(self) -> None:
        """Registers the safety net for an engine dropped without close().

        Detaches any previous registration (a restart replaced the
        process and thread), then registers `_close_abandoned_helper`
        with the current process and thread only, so the finalizer
        itself never keeps the engine alive. `close()` detaches it.
        """
        finalizer = getattr(self, "_abandon_finalizer", None)
        if finalizer is not None:
            finalizer.detach()
        self._abandon_finalizer = weakref.finalize(
            self,
            _close_abandoned_helper,
            self._proc,
            getattr(self, "_stderr_thread", None),
        )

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

    def _drain_stderr(self, proc: subprocess.Popen | None = None) -> None:
        if proc is None:
            proc = getattr(self, "_proc", None)
        if proc is None:
            return
        _drain_helper_stderr(proc, self._stderr_lines, weakref.ref(self))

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

    def _proc_stopped(self) -> bool:
        """True when the helper process sits in SIGSTOP state (Linux /proc)."""
        return _proc_is_stopped(getattr(self, "_proc", None))

    def _death_like(self) -> bool:
        """True when the helper is gone, stopped, or its stream desynced.

        An engine-reported error (a helper that answered with an error
        message) is not death-like: the stream stays in sync and the
        error propagates to the caller unchanged.
        """
        return (
            self._broken
            or self._proc.poll() is not None
            or self._proc_stopped()
        )

    def _restart_locked(self, reason: object) -> None:
        """Kills the dead helper and starts a fresh one. Lock must be held.

        The old process is killed outright: it is dead, stopped, or
        desynced, and a stopped process would not act on SIGTERM.
        Raises `EngineError` when the new helper cannot start; the
        restart count stays spent, so a later operation may retry
        while budget remains.
        """
        old = self._proc
        old_thread = self._stderr_thread
        self._restarts += 1
        self._generation_base += self._frames_handed_out
        self._frames_handed_out = 0
        log.warning(
            "lingospeak helper died (%s); starting a new helper "
            "(restart %s of %d in %.0fs window, total %d)",
            reason,
            len(self._death_times) if self._death_times else self._restarts,
            MAX_HELPER_RESTARTS,
            RESTART_WINDOW_S,
            self._restarts,
        )
        _collect_helper(old, graceful=False)
        _close_helper_streams(old)
        if old_thread is not threading.current_thread():
            old_thread.join(timeout=2)
        self._broken = False
        self._state_supported = False
        try:
            self._spawn(
                min(self._startup_timeout, RESTART_READY_TIMEOUT)
            )
        except BaseException as exc:
            self._broken = True
            raise EngineError(f"the helper restart failed: {exc}") from exc
        self._arm_abandon_finalizer()
        log.info(
            "lingospeak helper restarted (helper %s, generation base %d)",
            self.helper_version or "unreported",
            self._generation_base,
        )

    def _run_locked(self, op):
        """Runs `op` under the engine lock, restarting the helper on death.

        `op` rebuilds its payload and deadline each time it runs, so a
        retry after a restart sends a fresh command to the new helper.
        Helper-reported errors propagate unchanged; only a dead,
        stopped, or desynced helper is restarted, and only while
        restart budget remains. The lock must be held by the caller.
        """
        while True:
            try:
                if (
                    not self._closed
                    and hasattr(self, "_spawn_args")
                    and self._death_like()
                ):
                    raise EngineError("the helper is not running")
                return op()
            except EngineError as exc:
                # Engines assembled without __init__ (test doubles over
                # stub pipes) have no spawn arguments to restart from;
                # their errors propagate exactly as before.
                if (
                    self._closed
                    or not self._death_like()
                    or not hasattr(self, "_spawn_args")
                ):
                    raise
                if not self._note_death():
                    raise EngineError(
                        f"the helper died {MAX_HELPER_RESTARTS + 1} times within "
                        f"{RESTART_WINDOW_S:.0f}s and the restart budget is "
                        f"exhausted: {exc}"
                    ) from exc
                self._restart_locked(exc)

    def _note_death(self) -> bool:
        """Records one helper death; True while a restart is in budget.

        Deaths older than the window are forgotten, so a long call
        whose helper dies far apart restarts each time, while three
        deaths inside one minute give up: the third death is not
        restarted.
        """
        times = self._death_times
        if times is None:
            times = self._death_times = deque()
        now = time.monotonic()
        while times and now - times[0] > RESTART_WINDOW_S:
            times.popleft()
        times.append(now)
        return len(times) <= MAX_HELPER_RESTARTS

    def _pack_presented(self, presented: int | None) -> bytes:
        """Packs a presented serial for the current helper generation.

        Serials handed out by a previous (dead) helper name pictures
        the new helper never drew, so they pack as the empty payload:
        the helper anchors at its newest picture instead. Serials from
        the current generation subtract the generation base.
        """
        if presented is None:
            return b""
        local = presented - self._generation_base
        if local < 0:
            return b""
        return struct.pack("<Q", local)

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
            readable, _, _ = select.select(
                [fd], [], [], min(remaining, _LIVE_CHECK_INTERVAL_S)
            )
            if not readable:
                if self._proc_stopped():
                    self._broken = True
                    raise EngineError(
                        "the helper stopped responding (process stopped)"
                    )
                if self._proc.poll() is not None:
                    self._broken = True
                    tail = self._stderr_tail()
                    suffix = f": {tail}" if tail else ""
                    raise EngineError(
                        f"the helper exited unexpectedly (EOF){suffix}"
                    )
                continue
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
                    raise self._timeout_error("waiting to write to the helper", self._io_timeout)
                _, writable, _ = select.select(
                    [], [fd], [], min(remaining, _LIVE_CHECK_INTERVAL_S)
                )
                if not writable:
                    if self._proc_stopped():
                        self._broken = True
                        raise EngineError(
                            "the helper stopped responding (process stopped)"
                        )
                    if self._proc.poll() is not None:
                        self._broken = True
                        tail = self._stderr_tail()
                        suffix = f": {tail}" if tail else ""
                        raise EngineError(
                            f"the helper is not running (exit {self._proc.returncode}){suffix}"
                        )
                    continue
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
            self._run_locked(lambda: self._write_message(CMD_FEED, payload))

    def flush_tail(self) -> None:
        """Ends the current reply so its drawn tail can be pumped."""
        with self._lock:
            self._run_locked(lambda: self._write_message(CMD_FLUSH))

    def interrupt(self, presented: int | None = None) -> None:
        """Interrupts the current reply, closing from `presented` when given."""
        # An anchored interrupt carries the handed-out serial of the last
        # frame this caller actually presented (8-byte little-endian). The
        # legacy empty payload asks for the unanchored form, and helpers
        # older than 0.2.18 ignore the payload entirely.
        with self._lock:
            self._run_locked(
                lambda: self._write_message(
                    CMD_INTERRUPT, self._pack_presented(presented)
                )
            )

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
        with self._lock:
            return self._run_locked(lambda: self._pump_once(presented))

    def _pump_once(self, presented: int | None) -> list[EngineFrame]:
        # One deadline covers the poke write plus the batch read, so a slow
        # write cannot buy a second io_timeout window for the read.
        deadline = time.monotonic() + self._io_timeout
        self._write_message(
            CMD_POKE, self._pack_presented(presented), deadline=deadline
        )
        frames: list[EngineFrame] = []
        error: str | None = None
        while True:
            kind, msg_payload = self._read_message(
                deadline,
                "waiting for a response from the helper",
                self._io_timeout,
            )
            if kind == MSG_BATCH_END:
                break
            if kind == MSG_FRAME:
                try:
                    frames.append(_parse_frame(msg_payload))
                    self._frames_handed_out += 1
                except EngineError:
                    self._broken = True
                    raise
            elif kind == MSG_ENGINE_ERROR:
                error = msg_payload.decode("utf-8", "replace")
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
        with self._lock:
            return self._run_locked(lambda: self._idle_once(presented))

    def _idle_once(self, presented: int | None) -> EngineFrame:
        # One deadline covers the idle write plus the batch read (see pump_frames).
        deadline = time.monotonic() + self._io_timeout
        self._write_message(
            CMD_IDLE, self._pack_presented(presented), deadline=deadline
        )
        frame: EngineFrame | None = None
        error: str | None = None
        while True:
            kind, msg_payload = self._read_message(
                deadline,
                "waiting for a response from the helper",
                self._io_timeout,
            )
            if kind == MSG_BATCH_END:
                break
            if kind == MSG_FRAME:
                try:
                    frame = _parse_frame(msg_payload)
                    self._frames_handed_out += 1
                except EngineError:
                    self._broken = True
                    raise
            elif kind == MSG_ENGINE_ERROR:
                error = msg_payload.decode("utf-8", "replace")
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
            def _send_state() -> None:
                if self._state_supported:
                    self._write_message(CMD_STATE, bytes([state_code]))

            self._run_locked(_send_state)

    def close(self) -> None:
        """Ends the helper and collects it. Safe to call more than once.

        A live helper is always ended, even when the engine is broken:
        the shutdown write is skipped then because the stream is
        desynchronized, and the helper is killed outright. Otherwise
        the ladder is a short graceful wait after the shutdown write,
        then terminate, then kill (see `_collect_helper`); a helper
        still unreaped after the kill wait is handed to a daemon
        reaper thread, so `close()` never waits unboundedly and the
        process is still collected. The exit code is logged once.
        Worst case is about 7.5 s; a helper that answers shutdown
        ends in milliseconds. The abandon finalizer is detached:
        collection has happened here.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            proc = getattr(self, "_proc", None)
            if proc is None:
                return
            try:
                _collect_helper(
                    proc,
                    graceful=not self._broken,
                    state_supported=self._state_supported,
                )
            finally:
                _close_helper_streams(proc)
                thread = getattr(self, "_stderr_thread", None)
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=2)
                finalizer = getattr(self, "_abandon_finalizer", None)
                if finalizer is not None:
                    finalizer.detach()
