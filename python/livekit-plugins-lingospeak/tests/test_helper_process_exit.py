"""Helper process exit: every session end collects the helper process.

The fake helper speaks the real wire protocol over stdio (ready, poke
and idle batches, shutdown), so each session runs a real child
process. Children are counted through `ps` (present on Linux and
macOS): after every kind of end — normal close, helper crash with a
restart inside the call, crash without a restart, a cancelled
generator `aclose`, an engine dropped without `close()`, and a
helper that ignores shutdown and SIGTERM — no helper pid may remain
as a running child or a zombie (`<defunct>`), and the exit code is
logged exactly once per helper.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from livekit.plugins.lingospeak import (
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
    LingospeakVideoGenerator,
)
from livekit.plugins.lingospeak._engine import SubprocessEngine

FAKE_HELPER = textwrap.dedent(
    """
    import json, os, signal, struct, sys
    HEADER = struct.Struct("<BI")
    FRAME = struct.Struct("<IIIIB")
    mode = os.environ.get("REAP_FAKE_MODE", "normal")
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    def read_exact(n):
        buf = b""
        while len(buf) < n:
            chunk = sys.stdin.buffer.read(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf
    def send(kind, payload=b""):
        sys.stdout.buffer.write(HEADER.pack(kind, len(payload)) + payload)
        sys.stdout.buffer.flush()
    def frame(flags):
        audio = struct.pack("<640f", *([0.0] * 640))
        send(7, FRAME.pack(2, 2, 16000, 640, flags) + bytes(16) + audio)
    if mode == "die-at-start":
        raise SystemExit(3)
    send(10, json.dumps({"v": "0.2.140", "caps": ["state"]}).encode())
    try:
        while True:
            kind, length = HEADER.unpack(read_exact(HEADER.size))
            payload = read_exact(length) if length else b""
            if kind == 11 and mode != "stubborn":
                raise SystemExit(0)
            if kind == 4:
                frame(1)
                send(8)
            elif kind == 5:
                frame(4)
                send(8)
    except EOFError:
        raise SystemExit(0)
    """
)


@pytest.fixture(scope="module")
def helper_shim(tmp_path_factory):
    """One shim binary for the module, reused by every engine built here."""
    directory = tmp_path_factory.mktemp("reap-helper")
    script = directory / "fake_helper.py"
    script.write_text(FAKE_HELPER, encoding="utf-8")
    shim = directory / "helper-shim"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return str(shim)


def build_engine(shim: str) -> SubprocessEngine:
    # Harness plumbing, not behaviour: generous bounds so a slow or
    # contended machine fails neither helper startup nor a poke.
    return SubprocessEngine(shim, "unused", startup_timeout=60, io_timeout=30)


def _children() -> list[tuple[int, str]]:
    """Direct children of this process as (pid, stat), excluding `ps` itself."""
    proc = subprocess.Popen(
        ["ps", "-e", "-o", "pid=,ppid=,stat="],
        stdout=subprocess.PIPE,
        text=True,
    )
    out, _ = proc.communicate()
    me = str(os.getpid())
    children = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == me and int(parts[0]) != proc.pid:
            children.append((int(parts[0]), parts[2]))
    return children


def _wait_until(predicate, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _assert_pid_gone(pid: int) -> None:
    assert _wait_until(lambda: all(child != pid for child, _ in _children())), (
        f"helper pid {pid} still present (running or zombie): {_children()}"
    )


def _assert_no_children_left() -> None:
    assert _wait_until(lambda: not _children()), f"leftover children: {_children()}"


def _open_fd_count() -> int:
    fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
    return len(os.listdir(fd_dir))


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_twenty_sessions_leave_no_helper_behind(helper_shim, monkeypatch) -> None:
    """20 sessions across normal, crash+restart, crash+close and abandon.

    Every helper pid, including superseded generations, must be gone
    afterwards: neither running nor left as a zombie child.
    """
    monkeypatch.setenv("REAP_FAKE_MODE", "normal")
    pids: list[int] = []
    for index in range(20):
        kind = index % 4
        engine = build_engine(helper_shim)
        first_pid = engine._proc.pid
        pids.append(first_pid)
        engine.pump_frames()
        if kind == 0:
            engine.close()
        elif kind == 1:
            os.kill(first_pid, signal.SIGKILL)
            engine.pump_frames()  # restarts inside the call
            pids.append(engine._proc.pid)
            engine.close()
        elif kind == 2:
            os.kill(first_pid, signal.SIGKILL)
            # The crashed helper sits as a zombie until close collects it.
            # The stat string varies (plain "Z", or "Z" with modifier
            # letters), so match its first letter and dump the
            # children if it never appears.
            assert _wait_until(
                lambda: any(
                    pid == first_pid and stat.startswith("Z") for pid, stat in _children()
                )
                or all(p != first_pid for p, _ in _children())
            ), f"helper pid {first_pid} neither zombie nor gone: {_children()}"
            engine.close()
        else:
            del engine
            gc.collect()
    for pid in pids:
        _assert_pid_gone(pid)
    _assert_no_children_left()
    assert all("Z" not in stat for _, stat in _children())


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_fifty_sessions_leave_no_threads_files_or_children_behind(helper_shim, monkeypatch) -> None:
    monkeypatch.setenv("REAP_FAKE_MODE", "normal")
    gc.collect()
    baseline_threads = threading.active_count()
    baseline_fds = _open_fd_count()
    for _ in range(50):
        engine = build_engine(helper_shim)
        engine.pump_frames()
        engine.close()
    assert _wait_until(lambda: threading.active_count() <= baseline_threads), (
        f"threads grew: {baseline_threads} -> {threading.active_count()}"
    )
    assert _wait_until(lambda: _open_fd_count() <= baseline_fds + 1), (
        f"fds grew: {baseline_fds} -> {_open_fd_count()}"
    )
    _assert_no_children_left()


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_helper_exit_code_is_logged_once(helper_shim, monkeypatch, caplog) -> None:
    monkeypatch.setenv("REAP_FAKE_MODE", "normal")
    engine = build_engine(helper_shim)
    engine.pump_frames()
    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        engine.close()
        engine.close()
    exits = [r.getMessage() for r in caplog.records if "lingospeak helper exited" in r.getMessage()]
    assert exits == ["lingospeak helper exited (exit 0)"]

    caplog.clear()
    engine = build_engine(helper_shim)
    engine.pump_frames()
    os.kill(engine._proc.pid, signal.SIGKILL)
    with caplog.at_level(logging.INFO, logger="livekit.plugins.lingospeak"):
        engine.pump_frames()  # restart logs the crashed generation once
        engine.close()
    exits = [r.getMessage() for r in caplog.records if "lingospeak helper exited" in r.getMessage()]
    assert exits.count("lingospeak helper exited (exit -9)") == 1
    assert exits.count("lingospeak helper exited (exit 0)") == 1
    _assert_no_children_left()


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_stubborn_helper_close_is_bounded_and_collects(helper_shim, monkeypatch) -> None:
    """A helper ignoring shutdown and SIGTERM is killed and collected
    inside the bounded ladder, not left running or zombified."""
    monkeypatch.setenv("REAP_FAKE_MODE", "stubborn")
    engine = build_engine(helper_shim)
    pid = engine._proc.pid
    engine.pump_frames()
    start = time.monotonic()
    engine.close()
    elapsed = time.monotonic() - start
    assert elapsed < 8.0
    assert engine._proc.returncode == -signal.SIGKILL
    _assert_pid_gone(pid)
    _assert_no_children_left()


class _SlowMetering:
    """Metering whose close stalls like a slow final flush."""

    enabled = False

    async def aclose(self) -> None:
        await asyncio.sleep(30)

    async def start(self) -> None:
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_cancelled_generator_aclose_still_collects_helper(helper_shim, monkeypatch) -> None:
    """Cancelling `aclose` mid-flight (job shutdown) still collects.

    Three generator sessions end by cancelling their `aclose` task
    while the metering close is stalled; every helper must be gone.
    """
    monkeypatch.setenv("REAP_FAKE_MODE", "normal")
    pids: list[int] = []

    async def scenario() -> None:
        for _ in range(3):
            engine = build_engine(helper_shim)
            pids.append(engine._proc.pid)
            gen = LingospeakVideoGenerator(
                LingospeakAvatarConfig(avatar_package="unused"), engine=engine
            )
            agen = gen.__aiter__()
            try:
                await asyncio.wait_for(agen.__anext__(), timeout=5)
            except StopAsyncIteration:
                pass
            gen.metering = _SlowMetering()  # type: ignore[assignment]
            task = asyncio.create_task(gen.aclose())
            await asyncio.sleep(0.25)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # A second aclose is a no-op and must not hang or re-close.
            await asyncio.wait_for(gen.aclose(), timeout=5)

    asyncio.run(scenario())
    for pid in pids:
        _assert_pid_gone(pid)
    _assert_no_children_left()


class _SlowRunner:
    def __init__(self) -> None:
        self.closes = 0

    async def aclose(self) -> None:
        self.closes += 1
        await asyncio.sleep(30)


class _RecordingGenerator:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_session_teardown_cancellation_still_closes_generator() -> None:
    """A cancellation inside the runner close must not skip the
    generator close (the step that collects the helper)."""

    async def scenario() -> None:
        session = LingospeakAvatarSession(LingospeakAvatarConfig(avatar_package="unused"))
        runner = _SlowRunner()
        generator = _RecordingGenerator()
        session._runner = runner  # type: ignore[assignment]
        session._generator = generator  # type: ignore[assignment]
        task = asyncio.create_task(session.aclose())
        await asyncio.sleep(0.25)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runner.closes == 1
        assert generator.closed

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="the helper subprocess needs POSIX pipes")
def test_worker_aclose_cancellation_still_closes_generator() -> None:
    async def scenario() -> None:
        worker = AvatarWorker(LingospeakAvatarConfig(avatar_package="unused"))
        runner = _SlowRunner()
        generator = _RecordingGenerator()
        worker._runner = runner  # type: ignore[assignment]
        worker._generator = generator  # type: ignore[assignment]
        task = asyncio.create_task(worker.aclose())
        await asyncio.sleep(0.25)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runner.closes == 1
        assert generator.closed

    asyncio.run(scenario())
