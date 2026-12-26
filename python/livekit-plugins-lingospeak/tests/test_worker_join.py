"""A stalled first join gets one second attempt, and renewal does not wait for it.

The fake rooms send a real connect request through the SDK's FFI client,
whose transport is replaced by a recorder, so the settings each attempt
would send are read from the request itself.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import types

import pytest
from livekit import rtc
from livekit.rtc._ffi_client import FfiClient
from livekit.rtc._proto import ffi_pb2

from livekit.plugins.lingospeak import AvatarWorker, LingospeakAvatarConfig
from livekit.plugins.lingospeak import _join
from livekit.plugins.lingospeak.metering import HostedLease, ReportOutcome
from test_unit import FakeEngine
from test_wire_contract import BOUND
from test_worker_start_overlap import _BlockingRoom


@pytest.fixture
def requests(monkeypatch) -> list:
    sent: list = []

    real = FfiClient.instance.request

    def _record(req):
        if req.WhichOneof("message") != "connect":
            return real(req)
        sent.append(req)
        return types.SimpleNamespace(connect=types.SimpleNamespace(async_id=len(sent)))

    monkeypatch.setattr(FfiClient.instance, "request", _record)
    monkeypatch.setattr(_join, "FIRST_CONNECT_TIMEOUT_S", 0.05)
    return sent


class _JoinRoom(_BlockingRoom):
    """A room whose connect sends its request, then joins, stalls or fails."""

    def __init__(self, outcome: str = "join") -> None:
        super().__init__(connected=False)
        self.outcome = outcome
        self.release = asyncio.Event()
        self.disconnects = 0

    async def connect(self, url, token) -> None:
        req = ffi_pb2.FfiRequest()
        req.connect.url = url
        req.connect.token = token
        FfiClient.instance.request(req)
        if self.outcome == "stall":
            await self.release.wait()
        if self.outcome == "fail":
            raise RuntimeError("join failed")
        self._connected = True

    def drop(self) -> None:
        for cb in list(self._handlers.get("connection_state_changed", [])):
            cb(rtc.ConnectionState.CONN_DISCONNECTED)

    async def disconnect(self) -> None:
        self.disconnects += 1
        self._connected = False


def _rooms(monkeypatch, *outcomes: str) -> list[_JoinRoom]:
    pending = list(outcomes)
    made: list[_JoinRoom] = []

    def _factory() -> _JoinRoom:
        made.append(_JoinRoom(pending.pop(0)))
        return made[-1]

    monkeypatch.setattr(rtc, "Room", _factory)
    return made


def _config(**extra) -> LingospeakAvatarConfig:
    return LingospeakAvatarConfig(avatar_package="unused", sender_identity=BOUND, **extra)


async def _start(worker: AvatarWorker) -> None:
    await worker.start(url="wss://127.0.0.1:7880", token="t", engine=FakeEngine())


def _join_retries(req) -> int | None:
    options = req.connect.options
    return options.join_retries if options.HasField("join_retries") else None


@pytest.mark.parametrize("outcome", ["stall", "fail"])
def test_a_stalled_or_failed_first_join_is_replaced(monkeypatch, requests, outcome) -> None:
    rooms = _rooms(monkeypatch, outcome, "join")

    async def scenario() -> None:
        worker = AvatarWorker(_config())
        try:
            await asyncio.wait_for(_start(worker), 5)
            first, second = rooms
            assert worker._room is second
            assert [_join_retries(req) for req in requests] == [0, None]
            assert requests[0].connect.options.connect_timeout_ms == 50
            # Only the winning room can end the worker.
            first.drop()
            assert not worker._disconnected.is_set()
            second.drop()
            assert worker._disconnected.is_set()
            if outcome == "stall":
                # A late join of the abandoned attempt is dropped again.
                first.release.set()
                for _ in range(5):
                    await asyncio.sleep(0)
                assert first.disconnects == 1
                assert second.disconnects == 0
        finally:
            await worker.aclose()

    asyncio.run(scenario())


def test_a_quick_first_join_uses_one_room(monkeypatch, requests) -> None:
    rooms = _rooms(monkeypatch, "join")

    async def scenario() -> None:
        worker = AvatarWorker(_config())
        try:
            await _start(worker)
            assert worker._room is rooms[0] and len(rooms) == 1
            assert [_join_retries(req) for req in requests] == [0]
        finally:
            await worker.aclose()

    asyncio.run(scenario())


def test_no_second_attempt_when_the_settings_were_not_applied(monkeypatch, requests) -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def _connect(room) -> None:
            await release.wait()

        def _replace():
            raise AssertionError("second attempt without a single-attempt first one")

        room = object()
        task = asyncio.create_task(_join.join_room(room, _connect, _replace))
        await asyncio.sleep(0.15)
        assert not task.done()
        release.set()
        assert await task is room

    asyncio.run(scenario())


def test_the_real_room_connect_request_is_reached(requests) -> None:
    """The settings are applied to what `rtc.Room.connect` itself sends."""

    async def scenario() -> None:
        room = rtc.Room()

        async def _second(_room) -> None:
            return None

        replaced = object()

        async def _connect(target) -> None:
            if target is room:
                await target.connect("ws://127.0.0.1:1", "t")

        joined = await _join.join_room(room, _connect, lambda: replaced)
        assert joined is replaced
        assert _join_retries(requests[0]) == 0
        for task in list(_join._abandoned):
            task.cancel()
        await asyncio.gather(*_join._abandoned, return_exceptions=True)

    asyncio.run(scenario())


class _Reporter:
    def __init__(self) -> None:
        self.renewed: list[int] = []

    async def report(self, interval):
        return ReportOutcome(status="ack")

    async def renew(self, lease, **_kwargs):
        expires = lease.expires_at_unix_ms + 1000
        self.renewed.append(expires)
        return dataclasses.replace(lease, expires_at_unix_ms=expires, stop_after_ms=10_000)


def _hosted(reporter: _Reporter) -> LingospeakAvatarConfig:
    lease = HostedLease(
        lease_id="lease-1",
        epoch=1,
        fence=1,
        expires_at_unix_ms=int(time.time() * 1000) + 1000,
        stop_after_ms=1000,
    )
    return _config(hosted_billing=True, hosted_lease=lease, interval_reporter=reporter)


@pytest.mark.parametrize("join_fails", [False, True])
def test_the_lease_is_renewed_while_the_join_is_pending(
    monkeypatch, requests, join_fails
) -> None:
    monkeypatch.setattr(_join, "FIRST_CONNECT_TIMEOUT_S", 30.0)
    rooms = _rooms(monkeypatch, "stall", "fail")
    reporter = _Reporter()

    async def scenario() -> None:
        worker = AvatarWorker(_hosted(reporter))
        start = asyncio.create_task(_start(worker))
        try:
            for _ in range(300):
                if reporter.renewed:
                    break
                await asyncio.sleep(0.01)
            assert reporter.renewed and not start.done()
            metering = worker._metering
            assert metering.guard.expected_expires_at_ms == reporter.renewed[-1]
            if join_fails:
                rooms[0].outcome = "fail"
                rooms[0].release.set()
                with pytest.raises(RuntimeError, match="join failed"):
                    await start
                assert metering._closed and worker._metering is None
            else:
                rooms[0].release.set()
                await start
                assert worker._generator.metering is metering
        finally:
            await worker.aclose()
        assert metering._closed

    asyncio.run(scenario())
