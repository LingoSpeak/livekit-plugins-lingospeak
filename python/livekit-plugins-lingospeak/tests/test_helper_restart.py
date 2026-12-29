"""Same-call helper restart: a dead helper is replaced, the call goes on.

The fake helper speaks the real wire protocol over stdio (ready, poke
and idle batches, engine errors) so the subprocess engine's restart
path runs against a real process the test kills and stops itself.
Only when the restart budget is exhausted does the engine raise, and
a helper-reported error never restarts (the stream stayed in sync).
"""

from __future__ import annotations

import os
import struct
import textwrap

import pytest

from livekit.plugins.lingospeak._engine import (
    EngineError,
    SubprocessEngine,
)

_HEADER = struct.Struct("<BI")
_FRAME_HEADER = struct.Struct("<IIIIB")

FAKE_HELPER = textwrap.dedent(
    """
    import json, os, struct, sys
    HEADER = struct.Struct("<BI")
    FRAME = struct.Struct("<IIIIB")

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
        payload = FRAME.pack(2, 2, 16000, 640, flags) + bytes(16) + audio
        send(7, payload)

    log_path = os.environ.get("FAKE_HELPER_LOG", "")
    def log(cmd, payload):
        if log_path:
            presented = struct.unpack_from("<Q", payload, 0)[0] if len(payload) >= 8 else None
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": cmd, "len": len(payload),
                                     "presented": presented}) + "\\n")

    send(10, json.dumps({"v": os.environ.get("FAKE_HELPER_VERSION", "0.2.140"), "caps": ["state"]}).encode())
    try:
        while True:
            kind, length = HEADER.unpack(read_exact(HEADER.size))
            payload = read_exact(length) if length else b""
            if kind == 11:
                raise SystemExit(0)
            if kind == 4:  # poke
                log("poke", payload)
                if os.environ.get("FAKE_HELPER_DIE_ON_POKE") == "1":
                    raise SystemExit(1)
                if os.environ.get("FAKE_HELPER_ERROR_ON_POKE") == "1":
                    send(9, b"boom")
                else:
                    frame(1)
                send(8)
            elif kind == 5:  # idle
                log("idle", payload)
                frame(4)
                send(8)
            elif kind == 3:  # interrupt
                log("interrupt", payload)
            # feed (1), flush (2) and state (6) are fire-and-forget
    except EOFError:
        raise SystemExit(0)
    """
)


@pytest.fixture()
def helper_script(tmp_path):
    script = tmp_path / "fake_helper.py"
    script.write_text(FAKE_HELPER, encoding="utf-8")
    return script


def build_engine(script, **kwargs):
    """SubprocessEngine over the fake helper script via a shim binary."""
    import sys

    kwargs.setdefault("io_timeout", 5.0)
    kwargs.setdefault("startup_timeout", 10.0)
    # Build the engine around a tiny shim that execs python on the
    # script, ignoring the engine's --package arguments.
    return _EngineShim(script, sys.executable, **kwargs)


class _EngineShim:
    """An engine whose binary is a shim script running the fake helper."""

    def __new__(cls, script, python, **kwargs):
        import tempfile

        shim_dir = tempfile.mkdtemp(prefix="fake-helper-shim-")
        shim = os.path.join(shim_dir, "helper-shim")
        with open(shim, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\nexec "{python}" "{script}" "$@"\n')
        os.chmod(shim, 0o755)
        return SubprocessEngine(shim, "unused", **kwargs)


def kill_helper(engine) -> None:
    engine._proc.kill()
    engine._proc.wait(timeout=5)


def test_killed_helper_restarts_and_poke_succeeds(helper_script) -> None:
    engine = build_engine(helper_script)
    try:
        first = engine.pump_frames()
        assert len(first) == 1
        first_pid = engine._proc.pid
        kill_helper(engine)

        frames = engine.pump_frames()
        assert len(frames) == 1
        assert engine._proc.pid != first_pid
        assert engine._restarts == 1
        assert not engine.broken
    finally:
        engine.close()


def test_killed_at_rest_idle_restarts(helper_script) -> None:
    engine = build_engine(helper_script)
    try:
        assert engine.idle_frame().idle
        kill_helper(engine)
        assert engine.idle_frame().idle
        assert engine._restarts == 1
    finally:
        engine.close()


def test_feed_after_kill_reaches_new_helper(helper_script) -> None:
    from array import array

    engine = build_engine(helper_script)
    try:
        engine.feed(array("f", [0.0] * 160), 16000)
        kill_helper(engine)
        engine.feed(array("f", [0.0] * 160), 16000)
        engine.flush_tail()
        engine.interrupt()
        assert len(engine.pump_frames()) == 1
        assert engine._restarts == 1
    finally:
        engine.close()


def test_presented_serial_translated_across_restart(
    helper_script, tmp_path, monkeypatch
) -> None:
    import json

    log = tmp_path / "helper.log"
    monkeypatch.setenv("FAKE_HELPER_LOG", str(log))
    engine = build_engine(helper_script)
    try:
        engine.pump_frames()
        engine.pump_frames()  # two handed out by the first helper
        kill_helper(engine)
        engine.pump_frames()  # restart; one handed out by the second

        engine.idle_frame(presented=1)  # predates this generation
        engine.idle_frame(presented=2)  # first frame of this generation
        engine.idle_frame(presented=5)
        engine.close()
    finally:
        engine.close()
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    idles = [e["presented"] for e in entries if e["cmd"] == "idle"]
    assert idles[-3:] == [None, 0, 3]


def test_helper_killed_twice_in_a_row_recovers_twice(helper_script) -> None:
    engine = build_engine(helper_script)
    try:
        for _ in range(2):
            assert len(engine.pump_frames()) == 1
            kill_helper(engine)
        assert len(engine.pump_frames()) == 1
        assert engine._restarts == 2
    finally:
        engine.close()


def test_third_kill_within_window_exhausts_budget(helper_script) -> None:
    engine = build_engine(helper_script)
    try:
        for _ in range(2):
            assert len(engine.pump_frames()) == 1
            kill_helper(engine)
        assert len(engine.pump_frames()) == 1
        kill_helper(engine)
        with pytest.raises(EngineError, match="restart budget is exhausted"):
            engine.pump_frames()
        assert engine._restarts == 2
    finally:
        engine.close()


def test_deaths_far_apart_restart_again(helper_script) -> None:
    engine = build_engine(helper_script)
    try:
        for _ in range(2):
            assert len(engine.pump_frames()) == 1
            kill_helper(engine)
        assert len(engine.pump_frames()) == 1
        # Backdate the recorded deaths past the window (no sleeping):
        # the next death is a fresh first-in-window and restarts.
        engine._death_times = engine._death_times.__class__(
            t - 61.0 for t in engine._death_times
        )
        kill_helper(engine)
        assert len(engine.pump_frames()) == 1
        assert engine._restarts == 3
    finally:
        engine.close()


def test_restart_budget_exhausted_raises(helper_script, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_HELPER_DIE_ON_POKE", "1")
    engine = build_engine(helper_script)
    try:
        with pytest.raises(EngineError, match="restart budget"):
            engine.pump_frames()
        assert engine._restarts == 2
    finally:
        engine.close()


def test_engine_reported_error_does_not_restart(helper_script, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_HELPER_ERROR_ON_POKE", "1")
    engine = build_engine(helper_script)
    try:
        first_pid = engine._proc.pid
        with pytest.raises(EngineError, match="boom"):
            engine.pump_frames()
        assert engine._proc.pid == first_pid
        assert engine._restarts == 0
        assert not engine.broken
    finally:
        engine.close()


@pytest.mark.skipif(
    not os.path.exists("/proc/self/stat"),
    reason="stopped-process detection needs Linux /proc",
)
def test_stopped_helper_restarts_fast(helper_script) -> None:
    import signal
    import time

    engine = build_engine(helper_script, io_timeout=30.0)
    try:
        assert len(engine.pump_frames()) == 1
        first_pid = engine._proc.pid
        os.kill(first_pid, signal.SIGSTOP)
        started = time.monotonic()
        try:
            frames = engine.pump_frames()
        finally:
            if engine._proc.pid == first_pid:
                os.kill(first_pid, signal.SIGCONT)
        assert len(frames) == 1
        assert time.monotonic() - started < 5.0
        assert engine._proc.pid != first_pid
        assert engine._restarts == 1
    finally:
        engine.close()
