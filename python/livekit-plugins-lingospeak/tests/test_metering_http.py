"""Wire-level regression tests for hosted metering over a real local socket.

A miniature stand-in for the C hosted service runs on 127.0.0.1 with
``ThreadingHTTPServer``. The client side is the real ``HttpServiceReporter``
with its default urllib transport (no transport injection), driven through
``MeteringSession`` with a fake monotonic/wall clock. Assertions check the
rows and raw attempts observed by the server stub, not only client state.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import logging
import socket
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from livekit.plugins.lingospeak.avatar import LingospeakAvatarConfig
from livekit.plugins.lingospeak.version import __version__
from livekit.plugins.lingospeak.metering import (
    HostedLease,
    HttpServiceReporter,
    _StripAuthorizationOnRedirectHandler,
    LeaseGuard,
    LeaseRejected,
    MeterInterval,
    MeteringSession,
    StopReason,
)

TEST_TOKEN = "synthetic-service-token"
SENTINEL_FENCE = 987654321
INTERVAL_PATH = "/v1/service/hosted/intervals"
RENEW_PATH = "/v1/service/hosted/renew"
INTERVAL_FIELDS = {
    "lease_id",
    "epoch",
    "fence",
    "seq",
    "served_ms",
    "speaking_ms",
    "worker_id",
    "room",
    "dispatch_job_id",
    "rate_revision",
    "occurred_at_ms",
    "monotonic_ms",
    "final",
}
RENEW_FIELDS = {
    "lease_id",
    "epoch",
    "fence",
    "worker_id",
    "room",
    "dispatch_job_id",
    "rate_revision",
    "expected_expires_at_ms",
}
RENEW_EXTENSION_MS = 15000


class FakeClock:
    def __init__(self, mono: float = 1000.0, wall_s: float = 1700000000.0) -> None:
        self.mono = float(mono)
        self.wall_s = float(wall_s)

    def monotonic(self) -> float:
        return self.mono

    def wall_time(self) -> float:
        return self.wall_s

    def advance(self, seconds: float) -> None:
        self.mono += float(seconds)
        self.wall_s += float(seconds)


async def wait_until(predicate, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met within the bounded poll")


@dataclasses.dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict
    raw_body: bytes
    status: int | None = None
    dropped: bool = False
    response_body: dict | None = None


def _error_body(code: str, message: str) -> dict:
    return {"error": {"type": code, "code": code, "message": message}}


def _header_value(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _parsed_body(request: RecordedRequest) -> dict:
    try:
        parsed = json.loads(request.raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _payload_hash(parsed: dict) -> str:
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class StubState:
    """Miniature C hosted-service semantics for intervals and renewals."""

    def __init__(self, token: str = TEST_TOKEN) -> None:
        self.token = token
        self._lock = threading.Lock()
        self._leases: dict[str, dict] = {}
        self._current_fence: dict[str, int] = {}
        self._expired_leases: set[str] = set()
        self._dedup: dict[tuple, tuple[str, dict]] = {}
        self._drop_ack_once: set[tuple] = set()
        self._rows: list[dict] = []
        self._requests: list[RecordedRequest] = []
        self.extension_ms = RENEW_EXTENSION_MS
        self._suspended_leases: set[str] = set()
        self._denied_leases: set[str] = set()
        self._renew_ops: dict[str, tuple[str, dict]] = {}
        self._renew_holds: dict[str, int] = {}
        self._drop_renew_ack_once: set[str] = set()

    # -- programming interface used by tests ------------------------------

    def register_lease(self, lease: dict) -> None:
        with self._lock:
            self._leases[lease["lease_id"]] = dict(lease)
            self._current_fence[lease["lease_id"]] = int(lease["fence"])
            self._renew_holds.setdefault(lease["lease_id"], 0)

    def bump_fence(self, lease_id: str) -> int:
        with self._lock:
            self._current_fence[lease_id] = int(self._current_fence.get(lease_id, 0)) + 1
            return self._current_fence[lease_id]

    def expire_lease(self, lease_id: str) -> None:
        with self._lock:
            self._expired_leases.add(lease_id)

    def drop_ack_once(self, key: tuple) -> None:
        with self._lock:
            self._drop_ack_once.add(key)

    def suspend_lease(self, lease_id: str) -> None:
        with self._lock:
            self._suspended_leases.add(lease_id)

    def deny_lease(self, lease_id: str) -> None:
        with self._lock:
            self._denied_leases.add(lease_id)

    def drop_renew_ack_once(self, key: str) -> None:
        with self._lock:
            self._drop_renew_ack_once.add(key)

    def renew_holds(self, lease_id: str) -> int:
        with self._lock:
            return int(self._renew_holds.get(lease_id, 0))

    # -- snapshot interface used by assertions ----------------------------

    def snapshot_rows(self, lease_id: str | None = None) -> list[dict]:
        with self._lock:
            return [
                copy.deepcopy(row)
                for row in self._rows
                if lease_id is None or row.get("lease_id") == lease_id
            ]

    def snapshot_requests(self) -> list[RecordedRequest]:
        with self._lock:
            return [self._copy_request(req) for req in self._requests]

    def interval_attempts(self, lease_id: str, seq: int | None = None) -> list[RecordedRequest]:
        attempts = []
        for req in self.snapshot_requests():
            if not req.path.endswith(INTERVAL_PATH):
                continue
            parsed = _parsed_body(req)
            if parsed.get("lease_id") != lease_id:
                continue
            if seq is not None and parsed.get("seq") != seq:
                continue
            attempts.append(req)
        return attempts

    def renew_attempts(self, lease_id: str) -> list[RecordedRequest]:
        attempts = []
        for req in self.snapshot_requests():
            if not req.path.endswith(RENEW_PATH):
                continue
            if _parsed_body(req).get("lease_id") != lease_id:
                continue
            attempts.append(req)
        return attempts

    def post_count(self, path_suffix: str | None = None) -> int:
        return sum(
            1
            for req in self.snapshot_requests()
            if path_suffix is None or req.path.endswith(path_suffix)
        )

    @staticmethod
    def _copy_request(req: RecordedRequest) -> RecordedRequest:
        return dataclasses.replace(
            req,
            headers=dict(req.headers),
            response_body=copy.deepcopy(req.response_body),
        )

    # -- request handling (called from handler threads) -------------------

    def handle_post(self, path: str, headers: dict, raw_body: bytes) -> tuple[int, dict, bool]:
        with self._lock:
            record = RecordedRequest("POST", path, dict(headers), bytes(raw_body))
            self._requests.append(record)
            status, body, dropped = self._handle_locked(path, headers, raw_body, record)
            record.status = None if dropped else status
            record.dropped = dropped
            record.response_body = copy.deepcopy(body)
            return status, body, dropped

    def _handle_locked(
        self, path: str, headers: dict, raw_body: bytes, record: RecordedRequest
    ) -> tuple[int, dict, bool]:
        if _header_value(headers, "Authorization") != f"Bearer {self.token}":
            return 403, _error_body("ERR_FORBIDDEN", "forbidden"), False
        try:
            parsed = json.loads(bytes(raw_body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, _error_body("ERR_VALIDATION", "invalid JSON"), False
        if not isinstance(parsed, dict):
            return 400, _error_body("ERR_VALIDATION", "JSON object required"), False
        if path == INTERVAL_PATH:
            return self._handle_interval(parsed)
        if path == RENEW_PATH:
            return self._handle_renew(parsed)
        return 404, _error_body("ERR_NOT_FOUND", "not found"), False

    def _lease_ack(self, lease_id: str, *, duplicate: bool, terminal: bool) -> dict:
        lease = self._leases[lease_id]
        ack = dict(lease)
        ack.update(
            {
                "charged_mc": 0,
                "balance_mc": 1000000,
                "duplicate": bool(duplicate),
                "terminal": bool(terminal),
                "clamped": False,
                "overrun": False,
            }
        )
        return ack

    def _handle_interval(self, parsed: dict) -> tuple[int, dict, bool]:
        if set(parsed) != INTERVAL_FIELDS:
            return 400, _error_body("ERR_VALIDATION", "interval fields mismatch"), False
        lease_id = parsed["lease_id"]
        key = (lease_id, parsed["epoch"], parsed["fence"], parsed["seq"])
        payload_hash = _payload_hash(parsed)
        stored = self._dedup.get(key)
        if stored is not None and stored[0] == payload_hash:
            # Duplicate ack is checked BEFORE the fence, mirroring the C service:
            # an identical retry after a lost ACK (or a fence bump) still acks.
            return (
                200,
                self._lease_ack(lease_id, duplicate=True, terminal=bool(stored[1].get("final"))),
                False,
            )
        if lease_id not in self._leases:
            return 409, _error_body("ERR_NO_LEASE", "unknown lease"), False
        if int(parsed["fence"]) != int(self._current_fence.get(lease_id, parsed["fence"])):
            return 409, _error_body("ERR_STALE_FENCE", "stale fence"), False
        if parsed["epoch"] != self._leases[lease_id]["epoch"]:
            return 409, _error_body("ERR_STALE_FENCE", "stale epoch"), False
        if lease_id in self._expired_leases:
            return 409, _error_body("ERR_EXPIRED", "lease expired"), False
        if stored is not None:
            return 409, _error_body("ERR_STALE_FENCE", "seq reused with different payload"), False

        self._dedup[key] = (payload_hash, dict(parsed))
        self._rows.append(dict(parsed))
        if key in self._drop_ack_once:
            self._drop_ack_once.discard(key)
            ack = self._lease_ack(lease_id, duplicate=False, terminal=bool(parsed.get("final")))
            return 200, ack, True
        return (
            200,
            self._lease_ack(lease_id, duplicate=False, terminal=bool(parsed.get("final"))),
            False,
        )

    def _handle_renew(self, parsed: dict) -> tuple[int, dict, bool]:
        if set(parsed) != RENEW_FIELDS:
            return 400, _error_body("ERR_VALIDATION", "renew fields mismatch"), False
        lease_id = parsed["lease_id"]
        key = (
            f"hosted-renew:{lease_id}:{parsed['epoch']}:{parsed['fence']}"
            f":{parsed['expected_expires_at_ms']}"
        )
        payload_hash = _payload_hash(parsed)
        if lease_id not in self._leases:
            return 409, _error_body("ERR_NO_LEASE", "unknown lease"), False
        stored = self._leases[lease_id]
        if parsed["epoch"] != stored["epoch"]:
            return 409, _error_body("ERR_STALE_FENCE", "stale epoch"), False
        if int(parsed["fence"]) != int(self._current_fence.get(lease_id, parsed["fence"])):
            return 409, _error_body("ERR_STALE_FENCE", "stale fence"), False
        for field in ("worker_id", "room", "dispatch_job_id", "rate_revision"):
            if parsed[field] != stored.get(field):
                return 409, _error_body("ERR_STOPPED", "renew binding mismatch"), False
        if lease_id in self._suspended_leases or stored.get("mode") == "paid":
            return 403, _error_body("ERR_FORBIDDEN", "lease not renewable"), False
        if stored.get("terminal"):
            return 409, _error_body("ERR_LEASE_TERMINAL", "lease terminal"), False
        if lease_id in self._expired_leases:
            return 409, _error_body("ERR_EXPIRED", "lease expired"), False
        recorded = self._renew_ops.get(key)
        if recorded is not None:
            if recorded[0] == payload_hash:
                return 200, dict(recorded[1]), False
            return 409, _error_body("ERR_STOPPED", "renew payload conflict"), False
        if parsed["expected_expires_at_ms"] != stored["expires_at_unix_ms"]:
            return 409, _error_body("ERR_STOPPED", "renew expiry mismatch"), False
        if lease_id in self._denied_leases:
            return 402, _error_body("ERR_INSUFFICIENT_BALANCE", "insufficient balance"), False
        stored["expires_at_unix_ms"] = int(stored["expires_at_unix_ms"]) + int(self.extension_ms)
        stored["stop_after_ms"] = int(stored["stop_after_ms"]) + int(self.extension_ms)
        self._renew_holds[lease_id] = int(self._renew_holds.get(lease_id, 0)) + 1
        response = dict(stored)
        self._renew_ops[key] = (payload_hash, dict(response))
        if key in self._drop_renew_ack_once:
            self._drop_renew_ack_once.discard(key)
            return 200, response, True
        return 200, response, False


class _StubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length > 0 else b""
        stub: StubState = self.server.stub_state  # type: ignore[attr-defined]
        headers = dict(self.headers.items())
        _status, body, dropped = stub.handle_post(self.path, headers, raw_body)
        if dropped:
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass
            return
        payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.send_response(_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class StubServer:
    def __init__(self) -> None:
        self.state = StubState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        self._server.daemon_threads = True
        self._server.stub_state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._shutdown_done = False

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "StubServer":
        self._thread.start()
        return self

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


@pytest.fixture()
def stub_server():
    server = StubServer().start()
    try:
        yield server
    finally:
        server.shutdown()


def unique_lease_id(label: str) -> str:
    return f"lease-{label}-{uuid.uuid4().hex[:10]}"


def lease_dict(
    clock: FakeClock,
    lease_id: str,
    *,
    fence: int = 1,
    epoch: int = 1,
    stop_after_ms: int = 60000,
    expires_in_ms: int = 60000,
) -> dict:
    return {
        "lease_id": lease_id,
        "epoch": epoch,
        "fence": fence,
        "room": "room-http",
        "session_id": "session-http",
        "worker_id": "worker-http",
        "dispatch_job_id": "dispatch-http",
        "rate_revision": "rev-1",
        "expires_at_unix_ms": int(round(clock.wall_s * 1000)) + int(expires_in_ms),
        "stop_after_ms": int(stop_after_ms),
    }


def make_guard(client_lease: dict, clock: FakeClock) -> LeaseGuard:
    return LeaseGuard(
        HostedLease.from_dict(client_lease),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
    )


def make_reporter(stub: StubServer) -> HttpServiceReporter:
    # Real default urllib transport: no transport= injection.
    return HttpServiceReporter(
        stub.base_url,
        TEST_TOKEN,
        timeout_s=2.0,
        max_attempts=3,
        backoff_s=0.05,
    )


def make_session(
    guard: LeaseGuard,
    reporter: HttpServiceReporter,
    clock: FakeClock,
    *,
    drain_timeout_s: float = 2.0,
) -> MeteringSession:
    return MeteringSession(
        guard,
        reporter,
        report_interval_s=0.2,
        frame_s=0.04,
        clock=clock.monotonic,
        wall=clock.wall_time,
        poll_s=0.02,
        renew_before_s=0.5,
        drain_timeout_s=drain_timeout_s,
    )


def record_frames(session: MeteringSession, count: int, *, speech: bool = True) -> None:
    for _ in range(count):
        assert session.record_frame(speech=speech, idle=False) is True


def test_http_happy_path_acks_extends_lease_and_never_logs_fence(stub_server, caplog):
    caplog.set_level(logging.DEBUG, logger="livekit.plugins.lingospeak.metering")
    clock = FakeClock()
    lease_id = unique_lease_id("happy")
    client = lease_dict(
        clock, lease_id, fence=SENTINEL_FENCE, stop_after_ms=60000, expires_in_ms=60000
    )
    extended = lease_dict(
        clock, lease_id, fence=SENTINEL_FENCE, stop_after_ms=180000, expires_in_ms=180000
    )
    stub_server.state.register_lease(extended)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            for index in range(15):
                assert session.record_frame(speech=(index % 3 != 2), idle=False) is True
            await wait_until(
                lambda: (
                    session.stats["intervals_acked"] >= 3
                    and len(stub_server.state.snapshot_rows(lease_id)) >= 3
                )
            )
            assert guard.stop_reason is None
            assert guard.is_valid() is True
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())

    rows = stub_server.state.snapshot_rows(lease_id)
    assert [row["seq"] for row in rows] == [1, 2, 3]
    for row in rows:
        assert set(row) == INTERVAL_FIELDS
        assert row["served_ms"] == 200
        assert 0 <= row["speaking_ms"] <= row["served_ms"]
        assert row["fence"] == SENTINEL_FENCE
    attempts = stub_server.state.interval_attempts(lease_id)
    assert len(attempts) == 3
    for attempt in attempts:
        assert attempt.status == 200
        assert _header_value(attempt.headers, "Authorization") == f"Bearer {TEST_TOKEN}"
        parsed = _parsed_body(attempt)
        assert _header_value(attempt.headers, "Idempotency-Key") == (
            f"hosted:{lease_id}:{parsed['epoch']}:{parsed['seq']}"
        )
    # The ack carried the extended budget and the guard adopted it.
    assert guard.lease is not None
    assert guard.lease.stop_after_ms == 180000
    assert guard.lease.expires_at_unix_ms == extended["expires_at_unix_ms"]
    assert guard.remaining_s() is not None and guard.remaining_s() > 60.0
    assert str(SENTINEL_FENCE) not in caplog.text


def test_http_lost_ack_retries_byte_identical_and_server_dedups(stub_server, caplog):
    caplog.set_level(logging.DEBUG, logger="livekit.plugins.lingospeak.metering")
    clock = FakeClock()
    lease_id = unique_lease_id("lostack")
    client = lease_dict(clock, lease_id, fence=1)
    stub_server.state.register_lease(client)
    stub_server.state.drop_ack_once((lease_id, 1, 1, 1))
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            record_frames(session, 5)
            await wait_until(lambda: session.stats["intervals_acked"] >= 1)
            assert guard.stop_reason is None
            assert guard.is_valid() is True

            attempts = stub_server.state.interval_attempts(lease_id, seq=1)
            assert len(attempts) >= 2
            assert attempts[0].dropped is True
            assert attempts[0].raw_body == attempts[1].raw_body
            first = _parsed_body(attempts[0])
            second = _parsed_body(attempts[1])
            assert first["occurred_at_ms"] == second["occurred_at_ms"]
            assert first["monotonic_ms"] == second["monotonic_ms"]
            keys = {_header_value(attempt.headers, "Idempotency-Key") for attempt in attempts[:2]}
            assert keys == {f"hosted:{lease_id}:1:1"}
            assert attempts[1].status == 200
            assert attempts[1].response_body is not None
            assert attempts[1].response_body.get("duplicate") is True
            # Server recorded seq=1 exactly once despite the retry.
            assert [row["seq"] for row in stub_server.state.snapshot_rows(lease_id)] == [1]

            record_frames(session, 5)
            await wait_until(lambda: session.stats["intervals_acked"] >= 2)
            assert guard.stop_reason is None
            assert guard.is_valid() is True
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())
    assert [row["seq"] for row in stub_server.state.snapshot_rows(lease_id)] == [1, 2]


def test_http_stale_fence_stops_guard_and_freezes_posts(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("stale")
    client = lease_dict(clock, lease_id, fence=1)
    stub_server.state.register_lease(client)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            record_frames(session, 5)
            await wait_until(lambda: session.stats["intervals_acked"] >= 1)

            stub_server.state.bump_fence(lease_id)
            record_frames(session, 5)
            await wait_until(lambda: guard.stop_reason is StopReason.STALE_FENCE)

            assert session.record_frame(speech=True, idle=False) is False
            assert session.record_frame(speech=True, idle=False) is False
            frozen_count = stub_server.state.post_count(INTERVAL_PATH)
            await asyncio.sleep(0.2)
            assert session.record_frame(speech=True, idle=False) is False
            await asyncio.sleep(0.05)
            assert stub_server.state.post_count(INTERVAL_PATH) == frozen_count
            assert [row["seq"] for row in stub_server.state.snapshot_rows(lease_id)] == [1]
            rejected = stub_server.state.interval_attempts(lease_id, seq=2)
            assert len(rejected) == 1
            assert rejected[0].status == 409
            assert rejected[0].response_body is not None
            assert rejected[0].response_body["error"]["code"] == "ERR_STALE_FENCE"
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())


def test_http_renew_expired_raises_lease_rejected_expired(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("renewexp")
    client = lease_dict(clock, lease_id, fence=1)
    stub_server.state.register_lease(client)
    stub_server.state.expire_lease(lease_id)
    reporter = make_reporter(stub_server)
    lease = HostedLease.from_dict(client)

    async def scenario() -> None:
        with pytest.raises(LeaseRejected) as raised:
            await reporter.renew(lease)
        assert raised.value.reason is StopReason.EXPIRED

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 1
    assert attempts[0].status == 409
    assert attempts[0].response_body is not None
    assert attempts[0].response_body["error"]["code"] == "ERR_EXPIRED"
    assert _parsed_body(attempts[0]) == {
        "lease_id": lease_id,
        "epoch": 1,
        "fence": 1,
        "worker_id": "worker-http",
        "room": "room-http",
        "dispatch_job_id": "dispatch-http",
        "rate_revision": "rev-1",
        "expected_expires_at_ms": client["expires_at_unix_ms"],
    }
    assert _header_value(attempts[0].headers, "Idempotency-Key") == (
        f"hosted-renew:{lease_id}:1:1:{client['expires_at_unix_ms']}"
    )


def test_http_session_watchdog_renew_expiry_stops_guard_expired(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("watchdog")
    client = lease_dict(clock, lease_id, fence=1, stop_after_ms=2000, expires_in_ms=2000)
    stub_server.state.register_lease(client)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            stub_server.state.expire_lease(lease_id)
            clock.advance(1.6)
            await wait_until(lambda: guard.stop_reason is StopReason.EXPIRED)
            assert session.record_frame(speech=True, idle=False) is False
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 1
    assert attempts[0].status == 409
    assert attempts[0].response_body is not None
    assert attempts[0].response_body["error"]["code"] == "ERR_EXPIRED"


def test_http_disconnect_retains_pending_then_local_expiry_stops(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("disconnect")
    client = lease_dict(clock, lease_id, fence=1, stop_after_ms=60000, expires_in_ms=60000)
    stub_server.state.register_lease(client)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock, drain_timeout_s=0.5)

    async def scenario() -> None:
        await session.start()
        try:
            stub_server.shutdown()
            record_frames(session, 5)
            await wait_until(lambda: reporter.pending_count >= 1)
            assert reporter.pending_count >= 1
            assert session.pending_count >= 1

            clock.advance(61.0)
            assert guard.check() is False
            assert guard.stop_reason is StopReason.EXPIRED
            assert session.record_frame(speech=True, idle=False) is False
            assert reporter.pending_count >= 1
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())
    # Retention assertion does not need the server: the reporter still holds seq=1.
    assert reporter.pending_count >= 1


def test_http_env_lease_privacy_no_fence_in_logs(stub_server, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="livekit.plugins.lingospeak.metering")
    clock = FakeClock()
    lease_id = unique_lease_id("envlease")
    env_lease = lease_dict(
        clock, lease_id, fence=SENTINEL_FENCE, stop_after_ms=120000, expires_in_ms=120000
    )
    monkeypatch.setenv("LINGOSPEAK_HOSTED_LEASE_JSON", json.dumps(env_lease))
    monkeypatch.delenv("LINGOSPEAK_HOSTED_BILLING", raising=False)
    stub_server.state.register_lease(env_lease)

    resolved = LingospeakAvatarConfig().resolved_hosted_lease()
    assert resolved is not None
    assert resolved.lease_id == lease_id
    assert resolved.fence == SENTINEL_FENCE

    reporter = make_reporter(stub_server)
    interval = MeterInterval(
        lease_id=resolved.lease_id,
        epoch=resolved.epoch,
        fence=resolved.fence,
        seq=1,
        served_ms=1000,
        speaking_ms=400,
        worker_id=resolved.worker_id,
        room=resolved.room,
        dispatch_job_id=resolved.dispatch_job_id,
        rate_revision=resolved.rate_revision,
        occurred_at_ms=int(round(clock.wall_s * 1000)),
        monotonic_ms=int(round(clock.monotonic() * 1000)),
        final=False,
    )

    async def scenario() -> None:
        outcome = await reporter.report(interval)
        assert outcome.status == "ack"
        renewed = await reporter.renew(resolved)
        assert renewed is not None
        assert renewed.fence == SENTINEL_FENCE
        assert renewed.expires_at_unix_ms == env_lease["expires_at_unix_ms"] + RENEW_EXTENSION_MS
        assert renewed.stop_after_ms == env_lease["stop_after_ms"] + RENEW_EXTENSION_MS

    asyncio.run(scenario())

    assert [row["seq"] for row in stub_server.state.snapshot_rows(lease_id)] == [1]
    assert len(stub_server.state.renew_attempts(lease_id)) == 1
    assert str(SENTINEL_FENCE) not in caplog.text


def test_http_every_request_carries_product_user_agent(stub_server):
    expected = f"livekit-plugins-lingospeak/{__version__} (+https://lingospeak.ai)"
    clock = FakeClock()
    lease_id = unique_lease_id("useragent")
    client = lease_dict(clock, lease_id, fence=1, stop_after_ms=120000, expires_in_ms=120000)
    stub_server.state.register_lease(client)
    reporter = make_reporter(stub_server)
    lease = HostedLease.from_dict(client)
    interval = MeterInterval(
        lease_id=lease.lease_id,
        epoch=lease.epoch,
        fence=lease.fence,
        seq=1,
        served_ms=1000,
        speaking_ms=400,
        worker_id=lease.worker_id,
        room=lease.room,
        dispatch_job_id=lease.dispatch_job_id,
        rate_revision=lease.rate_revision,
        occurred_at_ms=int(round(clock.wall_s * 1000)),
        monotonic_ms=int(round(clock.monotonic() * 1000)),
        final=False,
    )

    async def scenario() -> None:
        outcome = await reporter.report(interval)
        assert outcome.status == "ack"
        assert await reporter.renew(lease) is not None

    asyncio.run(scenario())

    assert stub_server.state.interval_attempts(lease_id)
    assert stub_server.state.renew_attempts(lease_id)
    for attempt in stub_server.state.interval_attempts(lease_id):
        assert _header_value(attempt.headers, "User-Agent") == expected
    for attempt in stub_server.state.renew_attempts(lease_id):
        assert _header_value(attempt.headers, "User-Agent") == expected

    watchdog_lease_id = unique_lease_id("useragentwatchdog")
    watchdog_client = lease_dict(
        clock, watchdog_lease_id, fence=1, stop_after_ms=2000, expires_in_ms=2000
    )
    stub_server.state.register_lease(watchdog_client)
    guard = make_guard(watchdog_client, clock)
    session_reporter = make_reporter(stub_server)
    session = make_session(guard, session_reporter, clock)

    async def watchdog_scenario() -> None:
        await session.start()
        try:
            stub_server.state.expire_lease(watchdog_lease_id)
            clock.advance(1.6)
            await wait_until(lambda: guard.stop_reason is StopReason.EXPIRED)
        finally:
            await session.aclose(final=False)

    asyncio.run(watchdog_scenario())

    watchdog_attempts = stub_server.state.renew_attempts(watchdog_lease_id)
    assert len(watchdog_attempts) == 1
    for attempt in watchdog_attempts:
        assert _header_value(attempt.headers, "User-Agent") == expected


def test_http_watchdog_extends_four_generations_on_one_fence(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("fourgen")
    client = lease_dict(clock, lease_id, fence=7, stop_after_ms=12000, expires_in_ms=12000)
    stub_server.state.register_lease(client)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)
    initial_expires = int(client["expires_at_unix_ms"])

    async def scenario() -> None:
        await session.start()
        try:
            record_frames(session, 5)
            await wait_until(lambda: session.stats["intervals_acked"] >= 1)
            assert stub_server.state.renew_attempts(lease_id) == []
            for generation in range(1, 5):
                remaining = guard.remaining_s()
                assert remaining is not None
                clock.advance(remaining - 0.4)
                target = initial_expires + generation * RENEW_EXTENSION_MS
                await wait_until(lambda: guard.expected_expires_at_ms == target)
                assert guard.is_valid() is True
                assert session.record_frame(speech=True, idle=False) is True
                assert stub_server.state.renew_holds(lease_id) == generation
            clock.advance(float(guard.remaining_s() or 0.0) + 1.0)
            assert session.record_frame(speech=True, idle=False) is False
            assert guard.stop_reason is StopReason.EXPIRED
            await asyncio.sleep(0.15)
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())

    assert stub_server.state.renew_holds(lease_id) == 4
    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 4
    for index, attempt in enumerate(attempts):
        parsed = _parsed_body(attempt)
        assert set(parsed) == RENEW_FIELDS
        assert parsed["fence"] == 7
        expected = initial_expires + index * RENEW_EXTENSION_MS
        assert parsed["expected_expires_at_ms"] == expected
        assert _header_value(attempt.headers, "Idempotency-Key") == (
            f"hosted-renew:{lease_id}:1:7:{expected}"
        )
        assert attempt.status == 200


def test_http_renew_lost_ack_replays_without_extra_hold(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("renewlost")
    client = lease_dict(clock, lease_id, fence=3)
    stub_server.state.register_lease(client)
    initial_expires = int(client["expires_at_unix_ms"])
    key = f"hosted-renew:{lease_id}:1:3:{initial_expires}"
    stub_server.state.drop_renew_ack_once(key)
    reporter = make_reporter(stub_server)
    lease = HostedLease.from_dict(client)

    async def scenario() -> None:
        renewed = await reporter.renew(lease, remaining_s=30.0)
        assert renewed is not None
        assert renewed.expires_at_unix_ms == initial_expires + RENEW_EXTENSION_MS
        cached = await reporter.renew(lease, remaining_s=30.0)
        assert cached is renewed

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 2
    assert attempts[0].dropped is True
    assert attempts[0].raw_body == attempts[1].raw_body
    assert attempts[1].status == 200
    assert stub_server.state.renew_holds(lease_id) == 1

    fresh = make_reporter(stub_server)

    async def replay() -> None:
        renewed = await fresh.renew(lease)
        assert renewed is not None
        assert renewed.expires_at_unix_ms == initial_expires + RENEW_EXTENSION_MS

    asyncio.run(replay())
    assert stub_server.state.renew_holds(lease_id) == 1
    assert len(stub_server.state.renew_attempts(lease_id)) == 3


def test_http_renew_changed_payload_conflicts_without_extra_hold(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("renewchanged")
    client = lease_dict(clock, lease_id, fence=1)
    stub_server.state.register_lease(client)
    reporter = make_reporter(stub_server)
    lease = HostedLease.from_dict(client)

    async def scenario() -> None:
        renewed = await reporter.renew(lease)
        assert renewed is not None
        changed = dataclasses.replace(lease, room="room-other")
        with pytest.raises(LeaseRejected) as raised:
            await reporter.renew(changed)
        assert raised.value.reason is StopReason.STOPPED

    asyncio.run(scenario())

    assert stub_server.state.renew_holds(lease_id) == 1
    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 2
    keys = {_header_value(attempt.headers, "Idempotency-Key") for attempt in attempts}
    assert keys == {f"hosted-renew:{lease_id}:1:1:{client['expires_at_unix_ms']}"}
    assert attempts[0].raw_body != attempts[1].raw_body
    assert attempts[1].status == 409


def test_http_watchdog_denied_hold_stops_guard(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("denied")
    client = lease_dict(clock, lease_id, fence=1, stop_after_ms=2000, expires_in_ms=2000)
    stub_server.state.register_lease(client)
    stub_server.state.deny_lease(lease_id)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            clock.advance(1.6)
            await wait_until(lambda: guard.stop_reason is StopReason.INSUFFICIENT)
            assert session.record_frame(speech=True, idle=False) is False
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 1
    assert attempts[0].status == 402
    assert set(_parsed_body(attempts[0])) == RENEW_FIELDS
    assert stub_server.state.renew_holds(lease_id) == 0


def test_http_watchdog_suspension_stops_guard(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("suspended")
    client = lease_dict(clock, lease_id, fence=1, stop_after_ms=2000, expires_in_ms=2000)
    stub_server.state.register_lease(client)
    stub_server.state.suspend_lease(lease_id)
    guard = make_guard(client, clock)
    reporter = make_reporter(stub_server)
    session = make_session(guard, reporter, clock)

    async def scenario() -> None:
        await session.start()
        try:
            clock.advance(1.6)
            await wait_until(lambda: guard.stop_reason is StopReason.FORBIDDEN)
            assert session.record_frame(speech=True, idle=False) is False
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 1
    assert attempts[0].status == 403
    assert stub_server.state.renew_holds(lease_id) == 0


def test_http_renew_stale_epoch_rejected(stub_server):
    clock = FakeClock()
    lease_id = unique_lease_id("staleepoch")
    client = lease_dict(clock, lease_id, fence=1)
    stub_server.state.register_lease(client)
    reporter = make_reporter(stub_server)
    stale = dataclasses.replace(HostedLease.from_dict(client), epoch=2)

    async def scenario() -> None:
        with pytest.raises(LeaseRejected) as raised:
            await reporter.renew(stale)
        assert raised.value.reason is StopReason.STALE_FENCE

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(lease_id)
    assert len(attempts) == 1
    assert attempts[0].status == 409
    assert attempts[0].response_body is not None
    assert attempts[0].response_body["error"]["code"] == "ERR_STALE_FENCE"
    assert stub_server.state.renew_holds(lease_id) == 0


HOSTED_CONTRACT_FIXTURE_DIGEST = "97ce2f36736c685055a22ef90f5af19987a914370ccabfc369e548f4fab21a5a"


def load_hosted_contract_fixture() -> dict:
    path = Path(__file__).resolve().parent / "hosted-contract-fixture.json"
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def test_frozen_h0_fixture_digest_and_negative_cases():
    fixture = load_hosted_contract_fixture()
    assert (
        hashlib.sha256(canonical_json_bytes(fixture)).hexdigest() == HOSTED_CONTRACT_FIXTURE_DIGEST
    )

    mutated = copy.deepcopy(fixture)
    mutated["worker_bind"]["canonical_request"]["job_id"] = "job_other"
    assert (
        hashlib.sha256(canonical_json_bytes(mutated)).hexdigest() != HOSTED_CONTRACT_FIXTURE_DIGEST
    )

    renewal = fixture["renewal"]
    assert sorted(renewal["canonical_request"]) == sorted(renewal["wire_request_fields"])
    assert set(renewal["wire_request_fields"]) == RENEW_FIELDS
    bind = fixture["worker_bind"]["canonical_request"]
    assert renewal["canonical_request"]["dispatch_job_id"] == bind["dispatch_id"]
    assert renewal["canonical_request"]["dispatch_job_id"] != bind["job_id"]
    assert (
        renewal["canonical_request"]["expected_expires_at_ms"]
        == (fixture["worker_bind"]["claim_response_example"]["lease"]["expires_at_unix_ms"])
    )
    assert fixture["interval_wire"]["fields"] == [
        "lease_id",
        "epoch",
        "fence",
        "seq",
        "served_ms",
        "speaking_ms",
        "worker_id",
        "room",
        "dispatch_job_id",
        "rate_revision",
        "occurred_at_ms",
        "monotonic_ms",
        "final",
    ]
    assert set(fixture["interval_wire"]["fields"]) == INTERVAL_FIELDS


def test_frozen_h0_renewal_bytes_match_reporter_wire(stub_server):
    fixture = load_hosted_contract_fixture()
    claim_lease = dict(fixture["worker_bind"]["claim_response_example"]["lease"])
    stub_server.state.register_lease(claim_lease)
    reporter = HttpServiceReporter(
        stub_server.base_url,
        TEST_TOKEN,
        timeout_s=2.0,
        max_attempts=3,
        backoff_s=0.05,
        report_key=fixture["worker_bind"]["claim_response_example"]["report_key"],
    )
    lease = HostedLease.from_dict(claim_lease)

    async def scenario() -> None:
        renewed = await reporter.renew(
            lease,
            expected_expires_at_ms=fixture["renewal"]["canonical_request"][
                "expected_expires_at_ms"
            ],
            remaining_s=30.0,
        )
        assert renewed is not None
        assert renewed.expires_at_unix_ms == (
            claim_lease["expires_at_unix_ms"] + RENEW_EXTENSION_MS
        )

    asyncio.run(scenario())

    attempts = stub_server.state.renew_attempts(claim_lease["lease_id"])
    assert len(attempts) == 1
    expected_body = canonical_json_bytes(fixture["renewal"]["canonical_request"])
    assert attempts[0].raw_body == expected_body
    assert (
        hashlib.sha256(attempts[0].raw_body).hexdigest()
        == hashlib.sha256(expected_body).hexdigest()
    )
    key = _header_value(attempts[0].headers, "Idempotency-Key")
    assert _header_value(attempts[0].headers, "X-Lingospeak-Signature") == (
        "v1=04c0bae0149f2825fe44ffc173aaff633f04f1e0c04b5c4ab55ae792e605b5de"
    )
    assert key == fixture["renewal"]["key_template"].replace(
        "<lease_id>", claim_lease["lease_id"]
    ).replace("<epoch>", str(claim_lease["epoch"])).replace(
        "<fence>", str(claim_lease["fence"])
    ).replace("<expected_expires_at_ms>", str(claim_lease["expires_at_unix_ms"]))
    assert stub_server.state.renew_holds(claim_lease["lease_id"]) == 1


def test_redirect_handler_strips_authorization_cross_host_and_on_downgrade():
    handler = _StripAuthorizationOnRedirectHandler()

    def redirected_headers(start_url: str, new_url: str) -> dict:
        request = urllib.request.Request(
            start_url,
            data=b"{}",
            headers={"Authorization": "Bearer token", "Content-Type": "application/json"},
            method="POST",
        )
        new_request = handler.redirect_request(request, None, 302, "Found", {}, new_url)
        assert new_request is not None
        return new_request.headers

    same_host = redirected_headers(
        "https://api.example.test/v1/service/hosted/intervals",
        "https://api.example.test/other",
    )
    assert same_host.get("Authorization") == "Bearer token"

    cross_host = redirected_headers(
        "https://api.example.test/v1/service/hosted/intervals",
        "https://other.example.test/other",
    )
    assert "Authorization" not in cross_host

    downgrade = redirected_headers(
        "https://api.example.test/v1/service/hosted/intervals",
        "http://api.example.test/other",
    )
    assert "Authorization" not in downgrade
