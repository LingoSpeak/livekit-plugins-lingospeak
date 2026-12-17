"""Test-only cross-process fixture for the Node real-SFU sender test.

Runs the shipped Python avatar worker (`_make_runner`: bounded data-stream
receiver, generator, track publisher) in its own process against a recording
fake engine, so the Node test drives the frozen P0.1 byte stream over a real
SFU into the real receiver instead of a mock.

Usage:
    python_receiver_runner.py <jsonl-path> <sender-identity>

The room URL and token come from the `LIVEKIT_URL` / `LIVEKIT_TOKEN`
environment variables (never argv, never logged). Every engine event is
appended as one JSON line to the JSONL path: `connected` once the room
join completes, `ready` once the runner has started (its receiver waits
for the bound sender participant, so callers must join that participant
between the two), then `feed` (sample count and rate),
`flush_tail` (one per normally ended segment), `interrupt` (running total),
and `set_state` (state code: 0 idle, 1 listening, 2 thinking). The process
runs until SIGTERM/SIGINT, then closes the runner and exits.

The fake engine is the shared `FakeEngine` from the Python test suite
(`python/livekit-plugins-lingospeak/tests/test_unit.py`), subclassed with
the same hold-one-frame-back recording wrapper the Python real-SFU harness
uses (`RecordingEngine` in `test_real_sfu_two_agent.py`), plus JSONL
recording. Sender binding is the shipped `_make_runner` behaviour
(`sender_identity` must be set), not a reimplementation.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import threading
from array import array
from pathlib import Path

# The shared FakeEngine lives with the Python tests; this fixture sits in
# the Node package's test tree, four directories below the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "python/livekit-plugins-lingospeak/tests"))

from test_unit import FakeEngine  # noqa: E402

from livekit import rtc  # noqa: E402
from livekit.plugins.lingospeak import LingospeakAvatarConfig  # noqa: E402
from livekit.plugins.lingospeak.avatar import _make_runner  # noqa: E402


class Recorder:
    """Appends one JSON object per line, flushed on every record."""

    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._handle = path.open("a", encoding="utf-8")

    def record(self, **fields) -> None:
        line = json.dumps(fields)
        with self._lock:
            self._handle.write(line + "\n")
            self._handle.flush()

    def close(self) -> None:
        with self._lock:
            self._handle.close()


class RecordingEngine(FakeEngine):
    """FakeEngine that records every feed and holds one frame back.

    Holding the last pumped frame mirrors the real engine's tail marking:
    `flush_tail` can still flag that held frame `ends_reply` even when the
    input was fully drained before the segment end arrived. (Same wrapper
    as `RecordingEngine` in the Python real-SFU harness, plus recording.)
    """

    def __init__(self, recorder: Recorder) -> None:
        super().__init__()
        self._recorder = recorder
        self._held = None
        self._tail = False

    def feed(self, samples: array, sample_rate: int) -> None:
        self._recorder.record(event="feed", count=len(samples), rate=sample_rate)
        super().feed(samples, sample_rate)

    def flush_tail(self) -> None:
        self._recorder.record(event="flush_tail")
        self._tail = True
        super().flush_tail()

    def interrupt(self, presented=None) -> None:
        self._held = None
        self._tail = False
        super().interrupt()
        self._recorder.record(event="interrupt", interrupts=self.interrupts)

    def set_state(self, state_code: int) -> None:
        self._recorder.record(event="set_state", code=state_code)
        super().set_state(state_code)

    def pump_frames(self, presented=None) -> list:
        frames = super().pump_frames()
        combined = ([self._held] if self._held is not None else []) + frames
        self._held = None
        if not combined:
            return []
        if self._tail and not self.pending:
            combined[-1].ends_reply = True
            self._tail = False
            return combined
        self._held = combined.pop()
        return combined


async def main() -> int:
    if len(sys.argv) != 3:
        print("usage: python_receiver_runner.py <jsonl-path> <sender-identity>", file=sys.stderr)
        return 2
    jsonl_path = Path(sys.argv[1])
    sender_identity = sys.argv[2]
    url = os.environ.get("LIVEKIT_URL", "")
    token = os.environ.get("LIVEKIT_TOKEN", "")
    if not url or not token or not sender_identity:
        print("LIVEKIT_URL, LIVEKIT_TOKEN and a sender identity are required", file=sys.stderr)
        return 2

    recorder = Recorder(jsonl_path)
    engine = RecordingEngine(recorder)
    config = LingospeakAvatarConfig(
        avatar_package="unused",
        identity="lingospeak-avatar",
        sender_identity=sender_identity,
        url=url,
        token=token,
    )
    room = rtc.Room()
    runner = None
    generator = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    failed = False
    try:
        await room.connect(url, token)
        recorder.record(event="connected")
        runner, _receiver, generator = _make_runner(room, config, engine=engine)
        await runner.start()
        recorder.record(event="ready")
        await stop.wait()
    except Exception as exc:
        failed = True
        recorder.record(event="error", error=repr(exc))
    finally:
        if runner is not None:
            await runner.aclose()
        if generator is not None:
            await generator.aclose()
        if room.isconnected():
            await room.disconnect()
        recorder.record(event="closed")
        recorder.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
