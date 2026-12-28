from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import warnings

import pytest

from livekit.plugins.lingospeak.version import __version__
from livekit.plugins.lingospeak.metering import (
    DEFAULT_CALLER_DISCONNECT_GRACE_S,
    DEFAULT_CALLER_GONE_END_S,
    DEFAULT_REPORT_INTERVAL_S,
    HostedLease,
    HttpServiceReporter,
    IntervalAccumulator,
    LeaseGuard,
    LeaseRejected,
    MeterInterval,
    MeteringSession,
    NullReporter,
    ReportOutcome,
    StopReason,
    path_digest,
    retry_backoff_delay_s,
    sha256_digest,
)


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

    def advance_mono(self, seconds: float) -> None:
        self.mono += float(seconds)


class FakeSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(float(delay))


class FakeTransport:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple] = []
        self.handler = handler
        self.script: list = []

    def __call__(self, method, url, headers, body, timeout):
        body_bytes = bytes(body)
        try:
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, BaseException):
                    raise item
                status, payload = item
            elif self.handler is not None:
                status, payload = self.handler(method, url, headers, body_bytes)
            else:
                status, payload = 200, b"{}"
        except BaseException:
            self.calls.append((method, url, dict(headers), body_bytes, None))
            raise
        self.calls.append((method, url, dict(headers), body_bytes, int(status)))
        return int(status), payload

    def interval_calls(self):
        return [call for call in self.calls if call[1].endswith("/v1/service/hosted/intervals")]

    def renew_calls(self):
        return [call for call in self.calls if call[1].endswith("/v1/service/hosted/renew")]

    def successful_interval_bodies(self):
        return [
            call[3]
            for call in self.interval_calls()
            if call[4] is not None and 200 <= call[4] < 300
        ]


def _record_speech_chunk(recorder, clock: FakeClock, seconds: float = 1.0) -> int:
    """Records one second of speech frames at the current fake instant,
    then advances the fake clock by that second. Returns frames recorded."""
    frames = int(round(seconds / 0.04))
    recorded = 0
    for _ in range(frames):
        if recorder.record_frame(speech=True, idle=False):
            recorded += 1
    clock.advance(seconds)
    return recorded


async def wait_until(predicate, attempts: int = 300) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met within the bounded poll")


def make_lease(**overrides) -> HostedLease:
    data = {
        "lease_id": "lease-1",
        "epoch": 1,
        "fence": 1,
        "room": "room-1",
        "session_id": "session-1",
        "worker_id": "worker-1",
        "dispatch_job_id": "job-1",
        "rate_revision": "rev-1",
        "stop_after_ms": 60000,
    }
    data.update(overrides)
    return HostedLease.from_dict(data)


def make_interval(**overrides) -> MeterInterval:
    data = {
        "lease_id": "lease-1",
        "epoch": 1,
        "fence": 1,
        "seq": 1,
        "served_ms": 5000,
        "speaking_ms": 3000,
        "worker_id": "worker-1",
        "room": "room-1",
        "dispatch_job_id": "job-1",
        "rate_revision": "rev-1",
        "occurred_at_ms": 1700000000000,
        "monotonic_ms": 123456,
        "final": False,
    }
    data.update(overrides)
    return MeterInterval(**data)


def test_hosted_lease_from_dict_aliases_and_validation():
    lease = HostedLease.from_dict(
        {
            "lease_id": "lease-9",
            "epoch": 2,
            "fence": 3,
            "room": "room-9",
            "session_id": "session-9",
            "worker_id": "worker-9",
            "dispatch_job_id": "job-9",
            "rate_revision": "rev-9",
            "expires_at_unix_ms": 1700000001000,
            "stop_after_ms": 4500,
            "unknown_key": "ignored",
        }
    )
    assert lease.lease_id == "lease-9"
    assert lease.epoch == 2
    assert lease.fence == 3
    assert lease.expires_at_unix_ms == 1700000001000
    assert lease.stop_after_ms == 4500

    assert (
        HostedLease.from_dict(
            {"lease_id": "l", "epoch": 1, "fence": 1, "expires_at_ms": 60000}
        ).expires_at_unix_ms
        == 60000
    )
    assert (
        HostedLease.from_dict(
            {"lease_id": "l", "epoch": 1, "fence": 1, "expires_at": 61000}
        ).expires_at_unix_ms
        == 61000
    )
    assert (
        HostedLease.from_dict(
            {"lease_id": "l", "epoch": 1, "fence": 1, "expires_at": "1970-01-01T00:01:00Z"}
        ).expires_at_unix_ms
        == 60000
    )
    assert (
        HostedLease.from_dict(
            {"lease_id": "l", "epoch": 1, "fence": 1, "expires_at": "1970-01-01T01:01:00.500+01:00"}
        ).expires_at_unix_ms
        == 60500
    )
    priority = HostedLease.from_dict(
        {
            "lease_id": "l",
            "epoch": 1,
            "fence": 1,
            "expires_at_unix_ms": 111,
            "expires_at_ms": 222,
            "expires_at": 333,
        }
    )
    assert priority.expires_at_unix_ms == 111

    bad_payloads = [
        {},
        {"lease_id": ""},
        {"lease_id": 123, "epoch": 1, "fence": 1},
        {"lease_id": "l", "fence": 1},
        {"lease_id": "l", "epoch": "1", "fence": 1},
        {"lease_id": "l", "epoch": True, "fence": 1},
        {"lease_id": "l", "epoch": 1},
        {"lease_id": "l", "epoch": 1, "fence": 1.5},
        {"lease_id": "l", "epoch": -1, "fence": 1},
        {"lease_id": "l", "epoch": 1, "fence": -2},
    ]
    for payload in bad_payloads:
        with pytest.raises(ValueError):
            HostedLease.from_dict(payload)


def test_disabled_guard_and_session_preserve_unbilled_behavior():
    clock = FakeClock()
    guard = LeaseGuard(enabled=False, clock=clock.monotonic, wall=clock.wall_time)
    assert guard.is_valid() is True
    assert guard.check() is True
    assert guard.deadline is None
    assert guard.remaining_s() is None
    assert guard.stop_reason is None

    emitted = []
    accumulator = IntervalAccumulator(
        guard,
        frame_s=0.04,
        report_interval_s=0.2,
        clock=clock.monotonic,
        wall=clock.wall_time,
        emit=emitted.append,
    )
    assert accumulator.record_frame(speech=True, idle=False) is True
    assert accumulator.flush(final=True) is None
    assert emitted == []

    async def scenario() -> None:
        session = MeteringSession(
            guard, NullReporter(), clock=clock.monotonic, wall=clock.wall_time
        )
        assert session.enabled is False
        assert session.record_frame(speech=True, idle=False) is True
        assert session.flush(final=True) is None
        await session.start()
        await session.aclose()
        assert session.stats == {
            "intervals_emitted": 0,
            "intervals_acked": 0,
            "intervals_dropped": 0,
        }
        assert session.pending_count == 0

    asyncio.run(scenario())


def test_enabled_no_lease_fails_closed_once():
    clock = FakeClock()
    reasons = []
    guard = LeaseGuard(
        enabled=True, clock=clock.monotonic, wall=clock.wall_time, on_stop=reasons.append
    )
    assert guard.is_valid() is False
    assert guard.stop_reason is None
    assert reasons == []
    assert guard.check() is False
    assert guard.stop_reason is StopReason.NO_LEASE
    assert reasons == [StopReason.NO_LEASE]
    assert guard.check() is False
    assert reasons == [StopReason.NO_LEASE]
    assert guard.remaining_s() == 0.0


def test_stop_after_deadline_expires_and_callback_fires_once():
    clock = FakeClock(mono=100.0)
    reasons = []
    guard = LeaseGuard(
        make_lease(stop_after_ms=2000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
        on_stop=reasons.append,
    )
    assert guard.deadline == pytest.approx(102.0)
    assert guard.remaining_s() == pytest.approx(2.0)
    clock.advance_mono(1.9)
    assert guard.is_valid() is True
    assert guard.check() is True
    clock.advance_mono(0.2)
    assert guard.is_valid() is False
    assert reasons == []
    assert guard.check() is False
    assert guard.stop_reason is StopReason.EXPIRED
    assert reasons == [StopReason.EXPIRED]
    assert guard.check() is False
    assert guard.stop(StopReason.STOPPED) is False
    assert guard.stop_reason is StopReason.EXPIRED
    assert reasons == [StopReason.EXPIRED]


def test_stop_then_first_reason_wins():
    clock = FakeClock()
    reasons = []
    guard = LeaseGuard(
        make_lease(),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
        on_stop=reasons.append,
    )
    assert guard.stop(StopReason.REVOKED) is True
    assert guard.stop(StopReason.EXPIRED) is False
    assert guard.check() is False
    assert guard.stop_reason is StopReason.REVOKED
    assert reasons == [StopReason.REVOKED]


def test_earliest_budget_wins_and_no_budget_is_immediately_expired():
    clock = FakeClock(mono=100.0, wall_s=1700000000.0)
    expires_later = LeaseGuard(
        make_lease(stop_after_ms=1000, expires_at_unix_ms=1700000060000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
    )
    assert expires_later.deadline == pytest.approx(101.0)

    clock2 = FakeClock(mono=100.0, wall_s=1700000000.0)
    wall_earlier = LeaseGuard(
        make_lease(stop_after_ms=60000, expires_at_unix_ms=1700000002000),
        enabled=True,
        clock=clock2.monotonic,
        wall=clock2.wall_time,
    )
    assert wall_earlier.deadline == pytest.approx(102.0)
    clock2.advance_mono(2.0)
    assert wall_earlier.is_valid() is False

    clock3 = FakeClock(mono=100.0)
    no_budget_lease = HostedLease.from_dict({"lease_id": "lease-1", "epoch": 1, "fence": 1})
    no_budget = LeaseGuard(
        no_budget_lease, enabled=True, clock=clock3.monotonic, wall=clock3.wall_time
    )
    assert no_budget.deadline == pytest.approx(100.0)
    assert no_budget.remaining_s() == 0.0
    assert no_budget.is_valid() is False
    assert no_budget.check() is False
    assert no_budget.stop_reason is StopReason.EXPIRED


def test_accept_renewal_fence_epoch_and_stop_rules():
    clock = FakeClock(mono=100.0)
    guard = LeaseGuard(
        make_lease(stop_after_ms=2000), enabled=True, clock=clock.monotonic, wall=clock.wall_time
    )
    assert guard.deadline == pytest.approx(102.0)
    clock.advance_mono(1.0)
    assert guard.accept_renewal(make_lease(fence=2, stop_after_ms=10000)) is True
    assert guard.lease is not None and guard.lease.fence == 2
    assert guard.deadline == pytest.approx(111.0)

    unchanged_deadline = guard.deadline
    assert guard.accept_renewal(make_lease(fence=1, stop_after_ms=99999)) is False
    assert guard.deadline == unchanged_deadline
    assert guard.accept_renewal(make_lease(epoch=2, fence=3, stop_after_ms=99999)) is False
    assert guard.accept_renewal(make_lease(lease_id="other", fence=3, stop_after_ms=99999)) is False
    assert guard.deadline == unchanged_deadline

    assert guard.accept_renewal(make_lease(fence=2, stop_after_ms=5000)) is False
    assert guard.deadline == unchanged_deadline

    assert guard.stop(StopReason.REVOKED) is True
    assert guard.accept_renewal(make_lease(fence=9, stop_after_ms=60000)) is False

    disabled = LeaseGuard(
        make_lease(fence=1), enabled=False, clock=clock.monotonic, wall=clock.wall_time
    )
    assert disabled.accept_renewal(make_lease(fence=2)) is True
    assert disabled.lease is not None and disabled.lease.fence == 1


def test_accept_renewal_after_deadline_fails_closed():
    clock = FakeClock(mono=100.0)
    reasons = []
    guard = LeaseGuard(
        make_lease(stop_after_ms=2000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
        on_stop=reasons.append,
    )
    original_deadline = guard.deadline
    clock.advance_mono(2.5)
    assert guard.accept_renewal(make_lease(fence=2, stop_after_ms=60000)) is False
    assert guard.stop_reason is StopReason.EXPIRED
    assert reasons == [StopReason.EXPIRED]
    assert guard.deadline == original_deadline
    assert guard.lease is not None and guard.lease.fence == 1


def test_correlation_id_roundtrips_and_survives_renewal():
    clock = FakeClock(mono=100.0)
    lease = HostedLease.from_dict(
        {
            "lease_id": "lease-1",
            "epoch": 1,
            "fence": 1,
            "correlation_id": "corr-pre-dispatch-1",
            "stop_after_ms": 60000,
        }
    )
    assert lease.correlation_id == "corr-pre-dispatch-1"
    guard = LeaseGuard(lease, enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    renewal = HostedLease.from_dict(
        {"lease_id": "lease-1", "epoch": 1, "fence": 2, "stop_after_ms": 60000}
    )
    assert renewal.correlation_id == ""
    assert guard.accept_renewal(renewal) is True
    assert guard.lease is not None
    assert guard.lease.correlation_id == "corr-pre-dispatch-1"
    assert guard.accept_renewal(make_lease(fence=3, correlation_id="corr-other")) is True
    assert guard.lease is not None
    assert guard.lease.correlation_id == "corr-other"


def test_accumulator_counts_speech_idle_cadence_and_final():
    clock = FakeClock()
    emitted = []
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    accumulator = IntervalAccumulator(
        guard,
        frame_s=0.04,
        report_interval_s=2.0,
        clock=clock.monotonic,
        wall=clock.wall_time,
        emit=emitted.append,
    )
    for _ in range(25):
        assert accumulator.record_frame(speech=True, idle=False) is True
    for _ in range(25):
        assert accumulator.record_frame(speech=True, idle=True) is True
    assert len(emitted) == 1
    first = emitted[0]
    assert first.seq == 1
    assert first.served_ms == 2000
    assert first.speaking_ms == 1000
    assert first.final is False
    assert accumulator.total_served_s == pytest.approx(2.0)
    assert accumulator.total_speaking_s == pytest.approx(1.0)
    assert accumulator.pending_served_s == pytest.approx(0.0)
    assert accumulator.flush(final=True) is None
    assert len(emitted) == 1

    for _ in range(50):
        assert accumulator.record_frame(speech=False, idle=False) is True
    assert len(emitted) == 2
    second = emitted[1]
    assert second.seq == 2
    assert second.served_ms == 2000
    assert second.speaking_ms == 0

    for _ in range(10):
        assert accumulator.record_frame(speech=True, idle=False) is True
    final_interval = accumulator.flush(final=True)
    assert final_interval is not None
    assert final_interval.seq == 3
    assert final_interval.served_ms == 400
    assert final_interval.speaking_ms == 400
    assert final_interval.final is True
    assert accumulator.flush(final=True) is None
    assert len(emitted) == 3


def test_accumulator_one_second_cadence_sequences_monotonically():
    clock = FakeClock()
    emitted = []
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    accumulator = IntervalAccumulator(
        guard,
        frame_s=0.04,
        report_interval_s=1.0,
        clock=clock.monotonic,
        wall=clock.wall_time,
        emit=emitted.append,
    )
    for _ in range(50):
        assert accumulator.record_frame(speech=True, idle=False) is True
    assert [interval.seq for interval in emitted] == [1, 2]
    assert [interval.served_ms for interval in emitted] == [1000, 1000]
    assert [interval.speaking_ms for interval in emitted] == [1000, 1000]


def test_envelope_keys_and_payload_hash_are_canonical():
    interval = make_interval()
    envelope = interval.envelope()
    assert set(envelope) == {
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
    assert "charged_mc" not in envelope
    expected_hash = hashlib.sha256(
        json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert interval.payload_hash() == expected_hash
    assert make_interval().payload_hash() == interval.payload_hash()
    assert make_interval(speaking_ms=3001).payload_hash() != interval.payload_hash()


def test_meter_interval_v1_dict_round_trips_identically():
    legacy = make_interval().envelope()
    parsed = MeterInterval.from_dict(legacy)
    assert parsed.envelope_version == 1
    assert parsed.run_id == ""
    assert parsed.run_digest == ""
    assert parsed.scenario_digest == ""
    assert parsed.helper_digest == ""
    assert parsed.avatar_digest == ""
    assert parsed.frame_seq == 0
    assert parsed.frame_monotonic_ms == 0
    assert parsed.envelope() == legacy
    assert parsed.payload_hash() == make_interval().payload_hash()


def test_meter_interval_v2_envelope_and_from_dict_round_trip():
    interval = make_interval(
        envelope_version=2,
        run_id="run-1",
        run_digest="sha256:" + "a" * 64,
        scenario_digest="sha256:" + "b" * 64,
        helper_digest="sha256:" + "c" * 64,
        avatar_digest="sha256:" + "d" * 64,
        frame_seq=42,
        frame_monotonic_ms=123999,
    )
    envelope = interval.envelope()
    assert envelope["envelope_version"] == 2
    assert envelope["run_id"] == "run-1"
    assert envelope["run_digest"] == "sha256:" + "a" * 64
    assert envelope["scenario_digest"] == "sha256:" + "b" * 64
    assert envelope["helper_digest"] == "sha256:" + "c" * 64
    assert envelope["avatar_digest"] == "sha256:" + "d" * 64
    assert envelope["frame_seq"] == 42
    assert envelope["frame_monotonic_ms"] == 123999
    parsed = MeterInterval.from_dict(envelope)
    assert parsed == interval
    assert parsed.envelope() == envelope
    assert parsed.payload_hash() == interval.payload_hash()


def test_meter_interval_from_dict_infers_v2_and_ignores_unknown_keys():
    data = make_interval().envelope()
    data.update(
        {
            "run_digest": "sha256:" + "e" * 64,
            "frame_seq": 7,
            "unknown_future_field": {"x": 1},
        }
    )
    parsed = MeterInterval.from_dict(data)
    assert parsed.envelope_version == 2
    assert parsed.frame_seq == 7
    assert parsed.envelope()["run_digest"] == "sha256:" + "e" * 64
    assert "unknown_future_field" not in parsed.envelope()


def test_meter_interval_from_dict_wrong_typed_v2_fields_fall_back():
    parsed = MeterInterval.from_dict(
        {
            "lease_id": "l",
            "epoch": 1,
            "fence": 1,
            "seq": 1,
            "envelope_version": "two",
            "run_digest": None,
            "frame_seq": "x",
            "frame_monotonic_ms": 1.5,
            "final": "yes",
        }
    )
    assert parsed.envelope_version == 2  # inferred from the v2 keys present
    assert parsed.run_digest == ""
    assert parsed.frame_seq == 0
    assert parsed.frame_monotonic_ms == 0
    assert parsed.final is False
    assert parsed.envelope()["envelope_version"] == 2
    with pytest.raises(ValueError):
        MeterInterval.from_dict(["not", "a", "mapping"])


def test_accumulator_without_context_stays_v1_but_tracks_frames():
    clock = FakeClock()
    emitted = []
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    accumulator = IntervalAccumulator(
        guard,
        frame_s=0.04,
        report_interval_s=1.0,
        clock=clock.monotonic,
        wall=clock.wall_time,
        emit=emitted.append,
    )
    for _ in range(25):
        assert accumulator.record_frame(speech=True, idle=False) is True
    assert len(emitted) == 1
    interval = emitted[0]
    assert interval.frame_seq == 25
    assert interval.envelope_version == 1
    assert "frame_seq" not in interval.envelope()
    assert "run_digest" not in interval.envelope()


def test_accumulator_with_context_emits_v2_frames():
    clock = FakeClock()
    emitted = []
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    accumulator = IntervalAccumulator(
        guard,
        frame_s=0.04,
        report_interval_s=1.0,
        clock=clock.monotonic,
        wall=clock.wall_time,
        emit=emitted.append,
        run_id="run-1",
        run_digest="sha256:" + "a" * 64,
        scenario_digest="sha256:" + "b" * 64,
        helper_digest="sha256:" + "c" * 64,
        avatar_digest="sha256:" + "d" * 64,
    )
    for _ in range(50):
        clock.advance_mono(0.04)
        assert accumulator.record_frame(speech=True, idle=False) is True
    assert len(emitted) == 2
    first, second = emitted
    assert first.envelope_version == 2
    assert first.run_id == "run-1"
    assert first.frame_seq == 25
    assert second.frame_seq == 50
    assert 0 < first.frame_monotonic_ms < second.frame_monotonic_ms
    assert first.envelope()["frame_seq"] == 25
    assert MeterInterval.from_dict(first.envelope()) == first


def test_path_digest_file_directory_and_missing(tmp_path):
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    assert path_digest(target) == sha256_digest(b"abc")
    assert path_digest(target) == "sha256:" + hashlib.sha256(b"abc").hexdigest()
    assert path_digest(tmp_path / "missing") == ""
    package = tmp_path / "pkg"
    (package / "sub").mkdir(parents=True)
    (package / "x.txt").write_bytes(b"one")
    (package / "sub" / "y.txt").write_bytes(b"two")
    first = path_digest(package)
    assert first.startswith("sha256:") and len(first) == 71
    assert path_digest(package) == first
    (package / "x.txt").write_bytes(b"changed")
    assert path_digest(package) != first


def test_null_reporter_ack_and_no_renewal():
    async def scenario() -> None:
        reporter = NullReporter()
        outcome = await reporter.report(make_interval())
        assert outcome.status == "ack"
        assert outcome.lease is None
        assert await reporter.renew(make_lease()) is None

    asyncio.run(scenario())


def test_http_report_ack_headers_body_and_idempotency():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(200, b"{}")]
        reporter = HttpServiceReporter(
            "https://api.test/", "secret-token", transport=transport, sleep=FakeSleep()
        )
        interval = make_interval(seq=7)
        outcome = await reporter.report(interval)
        assert outcome.status == "ack"
        assert outcome.lease is None
        assert reporter.pending_count == 0
        assert reporter.dropped == 0
        assert len(transport.calls) == 1
        method, url, headers, body, status = transport.calls[0]
        assert method == "POST"
        assert url == "https://api.test/v1/service/hosted/intervals"
        assert headers == {
            "Authorization": "Bearer secret-token",
            "Content-Type": "application/json",
            "Idempotency-Key": "hosted:lease-1:1:7",
            "User-Agent": f"livekit-plugins-lingospeak/{__version__} (+https://lingospeak.ai)",
        }
        assert status == 200
        payload = json.loads(body.decode("utf-8"))
        assert payload == interval.envelope()
        assert payload["occurred_at_ms"] == 1700000000000
        assert "charged_mc" not in payload

    asyncio.run(scenario())


def test_http_reporter_signs_interval_and_renew_when_report_key_present():
    import base64 as _b64
    import hashlib as _hashlib
    import hmac as _hmac

    key_b64 = _b64.b64encode(bytes(range(32))).decode("ascii")

    async def scenario() -> None:
        transport = FakeTransport()
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep(), report_key=key_b64
        )
        outcome = await reporter.report(make_interval(seq=3))
        assert outcome.status == "ack"
        _m, _u, headers, body, _s = transport.calls[0]
        expected = "v1=" + _hmac.new(bytes(range(32)), body, _hashlib.sha256).hexdigest()
        assert headers["X-Lingospeak-Signature"] == expected
        lease = make_lease(expires_at_unix_ms=1700000060000)
        await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic)
        _m, _u, renew_headers, renew_body, _s = transport.calls[-1]
        expected_renew = (
            "v1=" + _hmac.new(bytes(range(32)), renew_body, _hashlib.sha256).hexdigest()
        )
        assert renew_headers["X-Lingospeak-Signature"] == expected_renew

    asyncio.run(scenario())


def test_http_reporter_omits_signature_without_key_and_rejects_bad_key():
    async def scenario() -> None:
        transport = FakeTransport()
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        await reporter.report(make_interval())
        assert "X-Lingospeak-Signature" not in transport.calls[0][2]

    asyncio.run(scenario())
    try:
        HttpServiceReporter("https://api.test", "token", report_key="not base64!!")
        raise AssertionError("invalid report_key must be refused")
    except ValueError:
        pass


def test_http_reporter_sends_product_user_agent_on_report_and_renew():
    expected = f"livekit-plugins-lingospeak/{__version__} (+https://lingospeak.ai)"

    async def scenario() -> None:
        transport = FakeTransport()
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        outcome = await reporter.report(make_interval())
        assert outcome.status == "ack"
        lease = make_lease(expires_at_unix_ms=1700000060000)
        await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic)
        assert transport.interval_calls()
        assert transport.renew_calls()
        for _method, _url, headers, _body, _status in transport.calls:
            assert headers["User-Agent"] == expected

    asyncio.run(scenario())


def test_http_report_ack_merges_partial_renewal_only_on_epoch_match():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(202, json.dumps({"stop_after_ms": 9000, "fence": 2}).encode("utf-8"))]
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        outcome = await reporter.report(make_interval())
        assert outcome.status == "ack"
        assert outcome.lease is not None
        assert outcome.lease.lease_id == "lease-1"
        assert outcome.lease.epoch == 1
        assert outcome.lease.fence == 2
        assert outcome.lease.stop_after_ms == 9000
        assert outcome.lease.room == "room-1"
        assert outcome.lease.worker_id == "worker-1"

        mismatch_transport = FakeTransport()
        mismatch_transport.script = [
            (200, json.dumps({"epoch": 99, "fence": 5, "stop_after_ms": 1000}).encode("utf-8"))
        ]
        mismatch_reporter = HttpServiceReporter(
            "https://api.test", "token", transport=mismatch_transport, sleep=FakeSleep()
        )
        mismatch_outcome = await mismatch_reporter.report(make_interval())
        assert mismatch_outcome.status == "ack"
        assert mismatch_outcome.lease is None

        stripped_transport = FakeTransport()
        stripped_transport.script = [
            (200, json.dumps({"fence": 5, "worker_id": ""}).encode("utf-8"))
        ]
        stripped_reporter = HttpServiceReporter(
            "https://api.test", "token", transport=stripped_transport, sleep=FakeSleep()
        )
        stripped_outcome = await stripped_reporter.report(make_interval())
        assert stripped_outcome.status == "ack"
        assert stripped_outcome.lease is None

    asyncio.run(scenario())


def test_http_report_retries_identical_bytes_until_ack():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(500, b"down"), OSError("network down"), (200, b"{}")]
        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.25,
            transport=transport,
            sleep=sleep,
        )
        interval = make_interval(seq=3, occurred_at_ms=1700000001234)
        outcome = await reporter.report(interval)
        assert outcome.status == "ack"
        assert reporter.pending_count == 0
        bodies = [call[3] for call in transport.interval_calls()]
        assert len(bodies) == 3
        assert bodies[0] == bodies[1] == bodies[2]
        assert json.loads(bodies[0].decode("utf-8"))["occurred_at_ms"] == 1700000001234
        assert len(transport.successful_interval_bodies()) == 1
        assert sleep.delays == [0.25, 0.5]

    asyncio.run(scenario())


def test_http_report_retry_exhaustion_retains_head_and_drain_acks_once():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(500, b"down"), (503, b"down"), (500, b"down")]
        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.25,
            transport=transport,
            sleep=sleep,
        )
        interval = make_interval(seq=4, occurred_at_ms=1700000007777)
        outcome = await reporter.report(interval)
        assert outcome.status == "retry"
        assert reporter.pending_count == 1
        assert sleep.delays == [0.25, 0.5]

        transport.script = [(200, b"{}")]
        drain_outcome = await reporter.drain()
        assert drain_outcome.status == "ack"
        assert reporter.pending_count == 0
        bodies = [call[3] for call in transport.interval_calls()]
        assert len(bodies) == 4
        assert all(body == bodies[0] for body in bodies)
        successes = transport.successful_interval_bodies()
        assert len(successes) == 1
        payload = json.loads(successes[0].decode("utf-8"))
        assert payload["seq"] == 4
        assert payload["occurred_at_ms"] == 1700000007777

    asyncio.run(scenario())


def test_http_report_malformed_transport_returns_are_retryable():
    async def scenario() -> None:
        calls = []

        def transport(method, url, headers, body, timeout):
            calls.append(bytes(body))
            if len(calls) == 1:
                return None
            if len(calls) == 2:
                return "not-a-status", object()
            return 200, b"{}"

        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.25,
            transport=transport,
            sleep=sleep,
        )
        outcome = await reporter.report(make_interval(seq=9))
        assert outcome.status == "ack"
        assert reporter.pending_count == 0
        assert len(calls) == 3
        assert calls[0] == calls[1] == calls[2]
        assert sleep.delays == [0.25, 0.5]

        bad_calls = []

        def bad_transport(method, url, headers, body, timeout):
            bad_calls.append(bytes(body))
            return None

        bad_sleep = FakeSleep()
        bad_reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=2,
            backoff_s=0.25,
            transport=bad_transport,
            sleep=bad_sleep,
        )
        bad_outcome = await bad_reporter.report(make_interval(seq=10))
        assert bad_outcome.status == "retry"
        assert bad_reporter.pending_count == 1
        assert len(bad_calls) == 2
        assert bad_sleep.delays == [0.25]

    asyncio.run(scenario())


def test_http_report_fifo_head_blocks_later_and_pending_overflow_fails_closed_and_logs(caplog):
    caplog.set_level(logging.WARNING)

    async def scenario() -> None:
        transport = FakeTransport(handler=lambda method, url, headers, body: (500, b"down"))
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=1,
            transport=transport,
            pending_max=2,
            sleep=FakeSleep(),
        )
        assert (await reporter.report(make_interval(seq=1))).status == "retry"
        assert reporter.pending_count == 1
        assert (await reporter.report(make_interval(seq=2))).status == "retry"
        assert reporter.pending_count == 2
        attempted_before_recovery = [
            json.loads(call[3].decode("utf-8"))["seq"] for call in transport.interval_calls()
        ]
        assert attempted_before_recovery == [1, 1]

        overflow_outcome = await reporter.report(make_interval(seq=3))
        assert overflow_outcome.status == "stop"
        assert overflow_outcome.reason == StopReason.STOPPED.value
        assert reporter.pending_count == 2
        assert reporter.dropped == 1
        overflow_messages = [
            record.getMessage()
            for record in caplog.records
            if "pending overflow" in record.getMessage()
        ]
        assert overflow_messages
        assert "lease_id=lease-1" in overflow_messages[-1]
        assert "dropped=1" in overflow_messages[-1]
        assert "pending_count=2" in overflow_messages[-1]
        assert "served_ms" not in overflow_messages[-1]
        assert "occurred_at_ms" not in overflow_messages[-1]
        attempted_before_recovery = [
            json.loads(call[3].decode("utf-8"))["seq"] for call in transport.interval_calls()
        ]
        assert attempted_before_recovery == [1, 1]

        transport.handler = lambda method, url, headers, body: (200, b"{}")
        assert (await reporter.drain()).status == "ack"
        assert reporter.pending_count == 0
        successful_seqs = [
            json.loads(body.decode("utf-8"))["seq"]
            for body in transport.successful_interval_bodies()
        ]
        assert successful_seqs == [1, 2]

    asyncio.run(scenario())


def test_http_report_stop_status_mappings_pop_head():
    async def scenario() -> None:
        cases = [
            (409, b'{"error":{"code":"ERR_STALE_FENCE"}}', "stale_fence"),
            (409, b'{"error":{"code":"ERR_LEASE_TERMINAL"}}', "terminal"),
            (
                409,
                b'{"error":{"type":"ERR_EXPIRED","code":"ERR_EXPIRED","message":"lease expired"}}',
                "expired",
            ),
            (
                409,
                b'{"error":{"type":"ERR_EXPIRED","code":"conflict","message":"lease expired"}}',
                "expired",
            ),
            (402, b'{"error":{"code":"ERR_INSUFFICIENT_BALANCE"}}', "insufficient_balance"),
            (403, b"{}", "forbidden"),
            (401, b"{}", "unauthenticated"),
            (400, b"{}", "stopped"),
            (404, b"{}", "stopped"),
        ]
        for status, body, expected_reason in cases:
            transport = FakeTransport()
            transport.script = [(status, body)]
            sleep = FakeSleep()
            reporter = HttpServiceReporter(
                "https://api.test", "token", max_attempts=3, transport=transport, sleep=sleep
            )
            outcome = await reporter.report(make_interval())
            assert outcome.status == "stop"
            assert outcome.reason == expected_reason
            assert reporter.pending_count == 0
            assert len(transport.interval_calls()) == 1
            assert sleep.delays == []

    asyncio.run(scenario())


def test_http_duplicate_ack_does_not_stop_or_block_next_interval():
    async def scenario() -> None:
        clock = FakeClock()
        guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
        transport = FakeTransport()
        transport.script = [
            (200, json.dumps({"duplicate": True, "terminal": True}).encode("utf-8")),
            (200, b"{}"),
        ]
        reporter = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        outcome = await reporter.report(make_interval(seq=1))
        assert outcome.status == "ack"
        assert outcome.lease is None
        assert reporter.pending_count == 0
        if outcome.lease is not None:
            guard.accept_renewal(outcome.lease)
        assert guard.is_valid() is True
        assert guard.stop_reason is None

        next_outcome = await reporter.report(make_interval(seq=2, occurred_at_ms=1700000009999))
        assert next_outcome.status == "ack"
        assert reporter.pending_count == 0
        assert guard.is_valid() is True
        assert guard.stop_reason is None
        successful_seqs = [
            json.loads(body.decode("utf-8"))["seq"]
            for body in transport.successful_interval_bodies()
        ]
        assert successful_seqs == [1, 2]

    asyncio.run(scenario())


def test_metering_session_duplicate_ack_keeps_guard_running():
    async def scenario() -> None:
        clock = FakeClock()
        duplicate_body = json.dumps({"duplicate": True, "terminal": True}).encode("utf-8")

        def handler(method, url, headers, body):
            if url.endswith("/v1/service/hosted/renew"):
                return 200, b"{}"
            return 200, duplicate_body

        transport = FakeTransport(handler=handler)
        reporter = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
        session = MeteringSession(
            guard,
            reporter,
            report_interval_s=0.2,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.5,
            drain_timeout_s=1.0,
        )
        await session.start()
        for _ in range(5):
            assert session.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session.stats["intervals_acked"] >= 1)
        assert guard.is_valid() is True
        assert guard.stop_reason is None

        for _ in range(5):
            assert session.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session.stats["intervals_acked"] >= 2)
        assert guard.is_valid() is True
        assert guard.stop_reason is None
        assert reporter.pending_count == 0
        await session.aclose(final=False)

    asyncio.run(scenario())


def test_http_renew_partial_body_without_advancing_expiry_is_not_accepted():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(200, json.dumps({"stop_after_ms": 12345, "fence": 7}).encode("utf-8"))]
        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test/", "token", transport=transport, sleep=sleep
        )
        lease = make_lease(expires_at_unix_ms=1700000060000)
        assert await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic) is None
        assert len(transport.renew_calls()) == 3
        assert len({call[3] for call in transport.renew_calls()}) == 1
        assert sleep.delays == [0.25, 0.5]
        method, url, headers, body, status = transport.renew_calls()[0]
        assert method == "POST"
        assert url == "https://api.test/v1/service/hosted/renew"
        assert headers["Idempotency-Key"] == "hosted-renew:lease-1:1:1:1700000060000"
        assert headers["Authorization"] == "Bearer token"
        assert json.loads(body.decode("utf-8")) == {
            "lease_id": "lease-1",
            "epoch": 1,
            "fence": 1,
            "worker_id": "worker-1",
            "room": "room-1",
            "dispatch_job_id": "job-1",
            "rate_revision": "rev-1",
            "expected_expires_at_ms": 1700000060000,
        }
        assert status == 200

    asyncio.run(scenario())


def test_http_renew_rejection_and_transient_failures():
    async def scenario() -> None:
        cases = [
            ((409, b'{"error":{"code":"ERR_LEASE_TERMINAL"}}'), StopReason.TERMINAL),
            ((409, b'{"error":{"code":"ERR_STALE_FENCE"}}'), StopReason.STALE_FENCE),
            (
                (
                    409,
                    b'{"error":{"type":"ERR_EXPIRED","code":"ERR_EXPIRED","message":"lease expired"}}',
                ),
                StopReason.EXPIRED,
            ),
            ((402, b"{}"), StopReason.INSUFFICIENT),
            ((403, b"{}"), StopReason.FORBIDDEN),
            ((401, b"{}"), StopReason.UNAUTHENTICATED),
        ]
        for response, expected_reason in cases:
            transport = FakeTransport()
            transport.script = [response]
            reporter = HttpServiceReporter(
                "https://api.test", "token", transport=transport, sleep=FakeSleep()
            )
            with pytest.raises(LeaseRejected) as raised:
                await reporter.renew(make_lease(expires_at_unix_ms=1700000060000))
            assert raised.value.reason is expected_reason

        for response in [
            (500, b"down"),
            (429, b"busy"),
            OSError("network down"),
            TimeoutError("timed out"),
        ]:
            transport = FakeTransport()
            transport.script = [response]
            reporter = HttpServiceReporter(
                "https://api.test", "token", transport=transport, sleep=FakeSleep()
            )
            assert await reporter.renew(make_lease(expires_at_unix_ms=1700000060000)) is None

    asyncio.run(scenario())


def test_metering_session_acks_cadence_and_final_flush():
    async def scenario() -> None:
        clock = FakeClock()
        transport = FakeTransport()
        reporter = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
        session = MeteringSession(
            guard,
            reporter,
            report_interval_s=1.0,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.5,
            drain_timeout_s=2.0,
        )
        await session.start()
        await session.start()
        for _ in range(25):
            assert session.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session.stats["intervals_acked"] >= 1)
        assert session.stats["intervals_emitted"] == 1

        for _ in range(10):
            assert session.record_frame(speech=True, idle=False) is True
        await session.aclose(final=True)
        assert session.stats == {
            "intervals_emitted": 2,
            "intervals_acked": 2,
            "intervals_dropped": 0,
            "reporter_dropped": 0,
        }
        payloads = [
            json.loads(body.decode("utf-8")) for body in transport.successful_interval_bodies()
        ]
        assert [payload["seq"] for payload in payloads] == [1, 2]
        assert payloads[0]["final"] is False
        assert payloads[1]["final"] is True
        assert payloads[1]["served_ms"] == 400
        await session.aclose(final=True)
        assert session.stats["intervals_emitted"] == 2
        assert len(transport.successful_interval_bodies()) == 2

    asyncio.run(scenario())


def test_final_interval_terminal_stop_race_settles_once():
    def handler(method, url, headers, body):
        payload = json.loads(body.decode("utf-8"))
        if payload.get("final"):
            return (
                409,
                b'{"error":{"type":"invalid_request","code":"ERR_LEASE_TERMINAL","message":"terminal"}}',
            )
        return (200, b"{}")

    async def scenario() -> None:
        clock = FakeClock()
        transport = FakeTransport(handler=handler)
        reporter = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
        session = MeteringSession(
            guard,
            reporter,
            report_interval_s=1.0,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.0,
            drain_timeout_s=1.0,
        )
        await session.start()
        for _ in range(25):
            assert session.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session.stats["intervals_acked"] >= 1)
        for _ in range(10):
            assert session.record_frame(speech=True, idle=False) is True
        await session.aclose(final=True)
        await session.aclose(final=True)
        assert guard.stop_reason is StopReason.TERMINAL
        final_attempts = [
            call[3]
            for call in transport.interval_calls()
            if json.loads(call[3].decode("utf-8")).get("final")
        ]
        assert len(final_attempts) == 1
        assert session.stats["intervals_acked"] == 1

    asyncio.run(scenario())


def test_reporter_dropped_coroutine_attribute_is_closed_quietly():
    class CoroutineDroppedReporter(NullReporter):
        async def dropped(self):
            return 3

    clock = FakeClock()
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    session = MeteringSession(
        guard,
        CoroutineDroppedReporter(),
        clock=clock.monotonic,
        wall=clock.wall_time,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        stats = session.stats
    assert "reporter_dropped" not in stats
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


def test_metering_session_expires_locally_and_fires_user_on_stop_once():
    async def scenario() -> None:
        clock = FakeClock()
        reasons = []
        guard = LeaseGuard(
            make_lease(stop_after_ms=100),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        session = MeteringSession(
            guard,
            NullReporter(),
            report_interval_s=5.0,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.0,
            drain_timeout_s=0.5,
            on_stop=reasons.append,
        )
        await session.start()
        assert session.record_frame(speech=True, idle=False) is True
        clock.advance_mono(0.2)
        assert session.record_frame(speech=True, idle=False) is False
        assert guard.stop_reason is StopReason.EXPIRED
        assert reasons == [StopReason.EXPIRED]
        assert session.record_frame(speech=True, idle=False) is False
        assert reasons == [StopReason.EXPIRED]
        await session.aclose(final=False)

    asyncio.run(scenario())


def test_metering_session_partition_expires_then_drain_resends_identical_envelope(caplog):
    caplog.set_level(logging.WARNING)

    async def scenario() -> None:
        clock = FakeClock()
        transport = FakeTransport(
            handler=lambda method, url, headers, body: (_ for _ in ()).throw(OSError("partition"))
        )
        reporter = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard = LeaseGuard(
            make_lease(stop_after_ms=1000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        session = MeteringSession(
            guard,
            reporter,
            report_interval_s=0.2,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.0,
            drain_timeout_s=0.3,
        )
        await session.start()
        for _ in range(5):
            assert session.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: len(transport.interval_calls()) >= 1)
        assert reporter.pending_count == 1

        clock.advance_mono(1.5)
        assert session.record_frame(speech=True, idle=False) is False
        assert guard.stop_reason is StopReason.EXPIRED
        await session.aclose(final=False)
        assert session.stats["intervals_dropped"] == 1
        assert session.stats["reporter_dropped"] == 0
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "hosted interval report failed" in message
            and "lease_id=lease-1" in message
            and "seq=1" in message
            and "attempt=1" in message
            for message in messages
        )
        assert any(
            "drain timed out" in message
            and "lease_id=lease-1" in message
            and "pending_count=1" in message
            and "outcome=retry" in message
            for message in messages
        )

        transport.handler = lambda method, url, headers, body: (200, b"{}")
        outcome = await reporter.drain()
        assert outcome.status == "ack"
        assert reporter.pending_count == 0
        bodies = [call[3] for call in transport.interval_calls()]
        assert bodies
        assert all(body == bodies[0] for body in bodies)
        successes = transport.successful_interval_bodies()
        assert len(successes) == 1
        payload = json.loads(successes[0].decode("utf-8"))
        assert payload["seq"] == 1
        assert payload["occurred_at_ms"] == int(clock.wall_s * 1000)

    asyncio.run(scenario())


def test_crash_reconnect_fence_rejects_stale_session_without_double_metering():
    async def scenario() -> None:
        clock = FakeClock()
        acked_keys: list[tuple] = []
        acked_set: set[tuple] = set()
        server_fence = {"lease-1": 1}

        def handler(method, url, headers, body):
            if url.endswith("/v1/service/hosted/renew"):
                return 200, b"{}"
            payload = json.loads(body.decode("utf-8"))
            if int(payload["fence"]) < server_fence[payload["lease_id"]]:
                return 409, b'{"error":{"code":"ERR_STALE_FENCE"}}'
            key = (payload["lease_id"], payload["epoch"], payload["fence"], payload["seq"])
            acked_keys.append(key)
            acked_set.add(key)
            return 200, b"{}"

        transport = FakeTransport(handler=handler)

        def make_session(fence: int, reporter: HttpServiceReporter):
            guard_local = LeaseGuard(
                make_lease(fence=fence),
                enabled=True,
                clock=clock.monotonic,
                wall=clock.wall_time,
            )
            session_local = MeteringSession(
                guard_local,
                reporter,
                report_interval_s=0.2,
                frame_s=0.04,
                clock=clock.monotonic,
                wall=clock.wall_time,
                poll_s=0.01,
                renew_before_s=0.5,
                drain_timeout_s=1.0,
            )
            return guard_local, session_local

        reporter_a = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard_a, session_a = make_session(1, reporter_a)
        await session_a.start()
        for _ in range(5):
            assert session_a.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session_a.stats["intervals_acked"] >= 1)

        server_fence["lease-1"] = 2

        reporter_b = HttpServiceReporter(
            "https://api.test", "token", max_attempts=1, transport=transport, sleep=FakeSleep()
        )
        guard_b, session_b = make_session(2, reporter_b)
        await session_b.start()
        for _ in range(5):
            assert session_b.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session_b.stats["intervals_acked"] >= 1)
        assert guard_b.is_valid() is True

        for _ in range(5):
            assert session_a.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: guard_a.stop_reason is StopReason.STALE_FENCE)
        assert session_a.stats["intervals_acked"] == 1

        for _ in range(5):
            assert session_b.record_frame(speech=True, idle=False) is True
        await wait_until(lambda: session_b.stats["intervals_acked"] >= 2)
        assert guard_b.is_valid() is True
        assert guard_b.stop_reason is None

        assert acked_keys == [
            ("lease-1", 1, 1, 1),
            ("lease-1", 1, 2, 1),
            ("lease-1", 1, 2, 2),
        ]
        assert len(acked_set) == len(acked_keys)
        assert (
            len(acked_set)
            == session_a.stats["intervals_acked"] + session_b.stats["intervals_acked"]
        )

        await session_a.aclose(final=False)
        await session_b.aclose(final=False)

    asyncio.run(scenario())


def test_guard_generations_stale_and_duplicate_acks_never_reset_deadline():
    clock = FakeClock(mono=100.0, wall_s=1700000000.0)
    guard = LeaseGuard(
        make_lease(expires_at_unix_ms=1700000010000, stop_after_ms=10000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
    )
    assert guard.expected_expires_at_ms == 1700000010000
    assert guard.deadline == pytest.approx(110.0)

    clock.advance(2.0)
    gen2 = make_lease(expires_at_unix_ms=1700000020000, stop_after_ms=20000)
    assert guard.accept_renewal(gen2) is True
    assert guard.expected_expires_at_ms == 1700000020000
    assert guard.deadline == pytest.approx(120.0)

    clock.advance(3.0)
    assert guard.accept_renewal(gen2) is False
    assert guard.deadline == pytest.approx(120.0)
    assert guard.lease is not None and guard.lease.expires_at_unix_ms == 1700000020000

    late_gen1 = make_lease(expires_at_unix_ms=1700000010000, stop_after_ms=10000)
    assert guard.accept_renewal(late_gen1) is False
    assert guard.deadline == pytest.approx(120.0)

    gen3 = make_lease(expires_at_unix_ms=1700000030000, stop_after_ms=30000)
    assert guard.accept_renewal(gen3) is True
    assert guard.deadline == pytest.approx(130.0)
    assert guard.expected_expires_at_ms == 1700000030000

    stale_epoch = make_lease(epoch=2, expires_at_unix_ms=1700000040000, stop_after_ms=40000)
    assert guard.accept_renewal(stale_epoch) is False
    assert guard.deadline == pytest.approx(130.0)

    no_expiry = make_lease(fence=9, stop_after_ms=99000)
    assert guard.accept_renewal(no_expiry) is False
    assert guard.deadline == pytest.approx(130.0)

    clock.advance(26.0)
    gen4 = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
    assert guard.accept_renewal(gen4) is False
    assert guard.stop_reason is StopReason.EXPIRED
    assert guard.check() is False


def test_http_renew_retries_identical_bytes_within_budget():
    async def scenario() -> None:
        clock = FakeClock()
        transport = FakeTransport()
        transport.script = [
            OSError("ack lost"),
            (
                200,
                json.dumps({"expires_at_unix_ms": 1700000075000, "stop_after_ms": 75000}).encode(
                    "utf-8"
                ),
            ),
        ]
        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.25,
            transport=transport,
            sleep=sleep,
        )
        lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
        renewed = await reporter.renew(lease, remaining_s=30.0, clock=clock.monotonic)
        assert renewed is not None
        assert renewed.expires_at_unix_ms == 1700000075000
        calls = transport.renew_calls()
        assert len(calls) == 2
        assert calls[0][3] == calls[1][3]
        assert calls[0][2]["Idempotency-Key"] == calls[1][2]["Idempotency-Key"]
        assert calls[0][2]["Idempotency-Key"] == "hosted-renew:lease-1:1:1:1700000060000"
        assert sleep.delays == [0.25]

        again = await reporter.renew(lease, remaining_s=30.0, clock=clock.monotonic)
        assert again is renewed
        assert len(transport.renew_calls()) == 2

    asyncio.run(scenario())


def test_http_renew_concurrent_requests_share_one_generation():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [
            (
                200,
                json.dumps({"expires_at_unix_ms": 1700000075000, "stop_after_ms": 75000}).encode(
                    "utf-8"
                ),
            )
        ]
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
        results = await asyncio.gather(
            reporter.renew(lease),
            reporter.renew(lease),
            reporter.renew(lease),
        )
        assert len(transport.renew_calls()) == 1
        assert results[0] is not None
        assert results[1] is results[0]
        assert results[2] is results[0]
        assert results[0].expires_at_unix_ms == 1700000075000

    asyncio.run(scenario())


def test_http_renew_stops_retrying_when_budget_exhausted():
    async def scenario() -> None:
        clock = FakeClock()

        def handler(method, url, headers, body):
            clock.advance_mono(100.0)
            raise OSError("network down")

        transport = FakeTransport(handler=handler)
        sleep = FakeSleep()
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.25,
            transport=transport,
            sleep=sleep,
        )
        lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
        assert await reporter.renew(lease, remaining_s=15.0, clock=clock.monotonic) is None
        assert len(transport.renew_calls()) == 1
        assert sleep.delays == []

    asyncio.run(scenario())


def test_http_renew_hung_transport_is_bounded():
    async def scenario() -> None:
        calls = []

        async def transport(method, url, headers, body, timeout):
            calls.append(bytes(body))
            await asyncio.sleep(30.0)
            return 200, b"{}"

        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=3,
            backoff_s=0.01,
            transport=transport,
            sleep=FakeSleep(),
        )
        lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
        started = asyncio.get_running_loop().time()
        result = await reporter.renew(lease, remaining_s=0.2)
        elapsed = asyncio.get_running_loop().time() - started
        assert result is None
        assert elapsed < 2.0
        assert len(calls) == 1

    asyncio.run(scenario())


def test_http_renew_missing_expected_expiry_fails_loud_without_io():
    async def scenario() -> None:
        transport = FakeTransport()
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        with pytest.raises(LeaseRejected) as raised:
            await reporter.renew(make_lease())
        assert raised.value.reason is StopReason.STOPPED
        assert transport.calls == []

    asyncio.run(scenario())


def test_http_renew_stale_ack_is_not_cached_and_retries_identical_bytes():
    async def scenario() -> None:
        valid = json.dumps({"expires_at_unix_ms": 1700000075000, "stop_after_ms": 75000}).encode(
            "utf-8"
        )
        for stale_body in (
            json.dumps({"expires_at_unix_ms": 1700000060000, "stop_after_ms": 60000}).encode(
                "utf-8"
            ),
            json.dumps(
                {
                    "lease_id": "lease-other",
                    "expires_at_unix_ms": 1700000075000,
                    "stop_after_ms": 75000,
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "epoch": 2,
                    "expires_at_unix_ms": 1700000075000,
                    "stop_after_ms": 75000,
                }
            ).encode("utf-8"),
            json.dumps(
                {
                    "room": "room-other",
                    "expires_at_unix_ms": 1700000075000,
                    "stop_after_ms": 75000,
                }
            ).encode("utf-8"),
        ):
            transport = FakeTransport()
            transport.script = [(200, stale_body), (200, valid)]
            reporter = HttpServiceReporter(
                "https://api.test", "token", transport=transport, sleep=FakeSleep()
            )
            lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
            renewed = await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic)
            assert renewed is not None
            assert renewed.expires_at_unix_ms == 1700000075000
            calls = transport.renew_calls()
            assert len(calls) == 2
            assert calls[0][3] == calls[1][3]
            again = await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic)
            assert again is renewed
            assert len(transport.renew_calls()) == 2

    asyncio.run(scenario())


def test_http_renew_zero_budget_sends_nothing():
    async def scenario() -> None:
        for remaining_s in (0.0, -5.0):
            transport = FakeTransport()
            reporter = HttpServiceReporter(
                "https://api.test", "token", transport=transport, sleep=FakeSleep()
            )
            lease = make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000)
            assert (
                await reporter.renew(lease, remaining_s=remaining_s, clock=FakeClock().monotonic)
                is None
            )
            assert transport.calls == []

    asyncio.run(scenario())


def test_watchdog_is_only_renew_caller_and_passes_remaining_budget():
    async def scenario() -> None:
        clock = FakeClock(mono=1000.0, wall_s=1700000000.0)
        renew_calls: list[dict] = []

        class CountingReporter:
            async def report(self, interval):
                return ReportOutcome(status="ack")

            async def renew(
                self, lease, *, expected_expires_at_ms=None, remaining_s=None, clock=None
            ):
                renew_calls.append(
                    {
                        "expected_expires_at_ms": expected_expires_at_ms,
                        "remaining_s": remaining_s,
                        "clock": clock,
                    }
                )
                return HostedLease.from_dict(
                    {
                        "lease_id": lease.lease_id,
                        "epoch": lease.epoch,
                        "fence": lease.fence,
                        "room": lease.room,
                        "session_id": lease.session_id,
                        "worker_id": lease.worker_id,
                        "dispatch_job_id": lease.dispatch_job_id,
                        "rate_revision": lease.rate_revision,
                        "expires_at_unix_ms": int(expected_expires_at_ms) + 15000,
                        "stop_after_ms": 15000,
                    }
                )

        guard = LeaseGuard(
            make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        session = MeteringSession(
            guard,
            CountingReporter(),
            report_interval_s=0.2,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=3.0,
            drain_timeout_s=0.5,
        )
        await session.start()
        try:
            for _ in range(5):
                assert session.record_frame(speech=True, idle=False) is True
            await asyncio.sleep(0.15)
            assert renew_calls == []
            clock.advance(58.0)
            await wait_until(lambda: len(renew_calls) == 1)
            call = renew_calls[0]
            assert call["expected_expires_at_ms"] == 1700000060000
            assert call["remaining_s"] == pytest.approx(2.0)
            assert call["clock"] == clock.monotonic
            assert guard.expected_expires_at_ms == 1700000075000
            await asyncio.sleep(0.1)
            assert len(renew_calls) == 1
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())


def test_watchdog_rejected_stale_and_mismatched_acks_never_extend_deadline(caplog):
    async def scenario() -> None:
        bad_variants = [
            {"expires_at_unix_ms": 1700000060000, "stop_after_ms": 60000},
            {
                "lease_id": "lease-other",
                "expires_at_unix_ms": 1700000075000,
                "stop_after_ms": 75000,
            },
            {"epoch": 2, "expires_at_unix_ms": 1700000075000, "stop_after_ms": 75000},
            {"fence": 0, "expires_at_unix_ms": 1700000075000, "stop_after_ms": 75000},
        ]
        for bad_fields in bad_variants:
            clock = FakeClock(mono=1000.0, wall_s=1700000000.0)
            renew_calls: list[object] = []

            class BadAckReporter:
                async def report(self, interval):
                    return ReportOutcome(status="ack")

                async def renew(self, lease, **kwargs):
                    renew_calls.append(object())
                    data = {
                        "lease_id": lease.lease_id,
                        "epoch": lease.epoch,
                        "fence": lease.fence,
                        "room": lease.room,
                        "session_id": lease.session_id,
                        "worker_id": lease.worker_id,
                        "dispatch_job_id": lease.dispatch_job_id,
                        "rate_revision": lease.rate_revision,
                        "expires_at_unix_ms": lease.expires_at_unix_ms,
                        "stop_after_ms": lease.stop_after_ms,
                    }
                    data.update(bad_fields)
                    return HostedLease.from_dict(data)

            guard = LeaseGuard(
                make_lease(expires_at_unix_ms=1700000060000, stop_after_ms=60000),
                enabled=True,
                clock=clock.monotonic,
                wall=clock.wall_time,
            )
            session = MeteringSession(
                guard,
                BadAckReporter(),
                report_interval_s=0.2,
                frame_s=0.04,
                clock=clock.monotonic,
                wall=clock.wall_time,
                poll_s=0.01,
                renew_before_s=3.0,
                drain_timeout_s=0.5,
            )
            await session.start()
            try:
                clock.advance(58.0)
                await wait_until(lambda: len(renew_calls) >= 1)
                await wait_until(
                    lambda: "hosted lease renew ack rejected lease_id=lease-1" in caplog.text
                )
                assert guard.expected_expires_at_ms == 1700000060000
                assert guard.deadline == pytest.approx(1060.0)
                assert session.record_frame(speech=True, idle=False) is True
                clock.advance(3.0)
                await wait_until(lambda: guard.stop_reason is StopReason.EXPIRED)
                assert session.record_frame(speech=True, idle=False) is False
                calls_at_stop = len(renew_calls)
                await asyncio.sleep(0.1)
                assert len(renew_calls) == calls_at_stop
            finally:
                await session.aclose(final=False)

    asyncio.run(scenario())


def test_metering_session_hung_renew_hard_stop_independent_of_watchdog():
    async def scenario() -> None:
        clock = FakeClock(mono=1000.0, wall_s=1700000000.0)
        entered: list[bytes] = []

        async def transport(method, url, headers, body, timeout):
            if url.endswith("/v1/service/hosted/renew"):
                entered.append(bytes(body))
                await asyncio.sleep(30.0)
                return 200, b"{}"
            return 200, b"{}"

        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            timeout_s=0.15,
            max_attempts=1,
            transport=transport,
            sleep=FakeSleep(),
        )
        guard = LeaseGuard(
            make_lease(expires_at_unix_ms=1700000002000, stop_after_ms=2000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        session = MeteringSession(
            guard,
            reporter,
            report_interval_s=0.2,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.5,
            drain_timeout_s=0.5,
        )
        await session.start()
        try:
            clock.advance(1.6)
            await wait_until(lambda: len(entered) == 1)
            clock.advance(1.0)
            assert session.record_frame(speech=True, idle=False) is False
            assert guard.stop_reason is StopReason.EXPIRED
            await wait_until(lambda: guard.stop_reason is StopReason.EXPIRED)
        finally:
            started = asyncio.get_running_loop().time()
            await session.aclose(final=False)
            assert asyncio.get_running_loop().time() - started < 2.0
        assert len(entered) == 1

    asyncio.run(scenario())


def test_http_reporter_rejects_non_https_and_non_loopback_base_urls():
    for url in (
        "http://api.example.test",
        "http://192.168.1.10:8080",
        "http://10.0.0.5",
        "ftp://api.example.test",
        "https://" + "user:pass@api.example.test",  # trufflehog:ignore -- dummy userinfo, rejected below
        "api.example.test",
        "",
    ):
        with pytest.raises(ValueError):
            HttpServiceReporter(url, "token")

    for url in (
        "https://api.example.test",
        "https://api.example.test:8443/v1",
        "http://127.0.0.1:8765",
        "http://127.5.0.1:8765",
        "http://[::1]:8765",
        "http://localhost:8765",
    ):
        reporter = HttpServiceReporter(url, "token")
        assert reporter.base_url == url.rstrip("/")


def test_http_renew_ack_stripping_binding_field_is_not_accepted():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [
            (
                200,
                json.dumps(
                    {
                        "fence": 2,
                        "expires_at_unix_ms": 1700000120000,
                        "worker_id": "",
                    }
                ).encode("utf-8"),
            )
        ] * 3
        reporter = HttpServiceReporter(
            "https://api.test", "token", transport=transport, sleep=FakeSleep()
        )
        lease = make_lease(expires_at_unix_ms=1700000060000)
        assert await reporter.renew(lease, remaining_s=30.0, clock=FakeClock().monotonic) is None
        assert len(transport.renew_calls()) == 3

    asyncio.run(scenario())


def test_meter_interval_from_dict_rejects_negative_counters():
    base = make_interval().envelope()
    for key in ("epoch", "fence", "seq", "served_ms", "speaking_ms"):
        payload = dict(base)
        payload[key] = -1
        with pytest.raises(ValueError):
            MeterInterval.from_dict(payload)


def test_accumulator_clamps_cumulative_speaking_to_wall_time_plus_two_seconds():
    frozen_clock = FakeClock()
    frozen_guard = LeaseGuard(
        make_lease(), enabled=True, clock=frozen_clock.monotonic, wall=frozen_clock.wall_time
    )
    frozen = IntervalAccumulator(
        frozen_guard,
        frame_s=0.04,
        report_interval_s=100.0,
        clock=frozen_clock.monotonic,
        wall=frozen_clock.wall_time,
        emit=lambda interval: None,
    )
    for _ in range(200):
        assert frozen.record_frame(speech=True, idle=False) is True
    clamped = frozen.flush(final=True)
    assert clamped is not None
    assert clamped.served_ms == 8000
    assert clamped.speaking_ms == 2000

    advancing_clock = FakeClock()
    advancing_guard = LeaseGuard(
        make_lease(), enabled=True, clock=advancing_clock.monotonic, wall=advancing_clock.wall_time
    )
    advancing = IntervalAccumulator(
        advancing_guard,
        frame_s=0.04,
        report_interval_s=100.0,
        clock=advancing_clock.monotonic,
        wall=advancing_clock.wall_time,
        emit=lambda interval: None,
    )
    for _ in range(200):
        advancing_clock.advance_mono(0.04)
        assert advancing.record_frame(speech=True, idle=False) is True
    unclamped = advancing.flush(final=True)
    assert unclamped is not None
    assert unclamped.served_ms == 8000
    assert unclamped.speaking_ms == 8000


def test_metering_session_queue_overflow_stops_guard_and_counts_drop():
    async def scenario() -> None:
        clock = FakeClock()
        guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
        session = MeteringSession(
            guard,
            NullReporter(),
            clock=clock.monotonic,
            wall=clock.wall_time,
            queue_max=1,
        )
        session._enqueue(make_interval(seq=1))
        session._enqueue(make_interval(seq=2))
        assert session.stats["intervals_emitted"] == 2
        assert session.stats["intervals_dropped"] == 1
        assert guard.stop_reason is StopReason.STOPPED

    asyncio.run(scenario())


def test_retry_backoff_delay_sequence_and_jitter_bounds():
    assert [retry_backoff_delay_s(failures, 1.0) for failures in range(10)] == [
        0.25,
        0.5,
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        30.0,
        30.0,
        30.0,
    ]
    for failures in range(12):
        low = retry_backoff_delay_s(failures, 0.75)
        mid = retry_backoff_delay_s(failures, 1.0)
        high = retry_backoff_delay_s(failures, 1.25)
        assert 0.0 < low <= mid <= high <= 30.0
    assert retry_backoff_delay_s(0, 0.75) == pytest.approx(0.1875)
    assert retry_backoff_delay_s(0, 1.25) == pytest.approx(0.3125)
    assert retry_backoff_delay_s(1000, 1.25) == 30.0


def test_report_cadence_default_unchanged_and_15s_path_is_exact():
    from livekit.plugins.lingospeak.avatar import LingospeakAvatarConfig

    clock = FakeClock()
    guard = LeaseGuard(make_lease(), enabled=True, clock=clock.monotonic, wall=clock.wall_time)
    accumulator = IntervalAccumulator(
        guard, clock=clock.monotonic, wall=clock.wall_time, emit=lambda interval: None
    )
    assert DEFAULT_REPORT_INTERVAL_S == 5.0
    assert accumulator.report_interval_s == 5.0
    session = MeteringSession(guard, NullReporter(), clock=clock.monotonic, wall=clock.wall_time)
    assert session.accumulator.report_interval_s == 5.0
    assert LingospeakAvatarConfig().meter_report_interval_s == 5.0

    advancing_clock = FakeClock()
    advancing_guard = LeaseGuard(
        make_lease(stop_after_ms=600000),
        enabled=True,
        clock=advancing_clock.monotonic,
        wall=advancing_clock.wall_time,
    )
    emitted: list[MeterInterval] = []
    slow = IntervalAccumulator(
        advancing_guard,
        frame_s=1.0,
        report_interval_s=15.0,
        clock=advancing_clock.monotonic,
        wall=advancing_clock.wall_time,
        emit=emitted.append,
    )
    for _ in range(14):
        advancing_clock.advance_mono(1.0)
        assert slow.record_frame(speech=True, idle=False) is True
    assert emitted == []
    advancing_clock.advance_mono(1.0)
    assert slow.record_frame(speech=True, idle=False) is True
    assert len(emitted) == 1
    assert emitted[0].seq == 1
    assert emitted[0].served_ms == 15000
    assert emitted[0].speaking_ms == 15000
    assert emitted[0].final is False
    for _ in range(7):
        advancing_clock.advance_mono(1.0)
        assert slow.record_frame(speech=False, idle=True) is True
    assert len(emitted) == 1
    final = slow.flush(final=True)
    assert final is not None
    assert final.seq == emitted[0].seq + 1
    assert final.served_ms == 7000
    assert final.speaking_ms == 0
    assert final.final is True
    assert emitted[0].served_ms + final.served_ms == 22000


class _ScriptedSessionReporter:
    def __init__(self, report_outcomes, drain_outcome=None, raise_error=None):
        self._report_outcomes = list(report_outcomes)
        self._drain_outcome = drain_outcome
        self._raise_error = raise_error
        self.report_calls = 0
        self.drain_calls = 0
        self.retained: list[MeterInterval] = []

    @property
    def pending_count(self) -> int:
        return len(self.retained)

    async def report(self, interval):
        self.report_calls += 1
        if self._raise_error is not None:
            self.retained.append(interval)
            raise self._raise_error
        outcome = self._report_outcomes.pop(0)
        if outcome.status == "retry":
            self.retained.append(interval)
        elif outcome.status == "ack" and self.retained:
            self.retained = [item for item in self.retained if item is not interval]
        return outcome

    async def drain(self):
        self.drain_calls += 1
        outcome = self._drain_outcome or ReportOutcome(status="retry", http_status=503)
        if outcome.status == "ack":
            self.retained.clear()
        elif outcome.status == "stop":
            self.retained.clear()
        return outcome


def _make_backoff_session(reporter, clock, **overrides):
    guard = LeaseGuard(
        make_lease(stop_after_ms=600000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
    )
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(float(delay))

    kwargs = {
        "clock": clock.monotonic,
        "wall": clock.wall_time,
        "poll_s": 0.01,
        "renew_before_s": 0.0,
        "drain_timeout_s": 0.5,
        "retry_sleep": fake_sleep,
        "retry_jitter": lambda: 1.0,
    }
    kwargs.update(overrides)
    session = MeteringSession(guard, reporter, **kwargs)
    return guard, session, delays


def test_reporter_loop_backoff_doubles_resets_on_ack_and_stops_on_final(caplog):
    caplog.set_level(logging.WARNING)

    async def scenario() -> None:
        clock = FakeClock()
        reporter = _ScriptedSessionReporter(
            [
                ReportOutcome(status="retry", http_status=500),
                ReportOutcome(status="retry", http_status=502),
                ReportOutcome(status="retry", http_status=503),
                ReportOutcome(status="ack"),
                ReportOutcome(status="retry", http_status=500),
                ReportOutcome(status="stop", reason=StopReason.STOPPED.value),
                ReportOutcome(status="ack"),
            ]
        )
        guard, session, delays = _make_backoff_session(reporter, clock)
        await session.start()
        try:
            for seq in range(1, 8):
                session._enqueue(make_interval(seq=seq))
            await wait_until(
                lambda: guard.stop_reason is StopReason.STOPPED and reporter.report_calls == 6
            )
            assert delays == [0.25, 0.5, 1.0, 0.25]
            assert reporter.report_calls == 6
            await asyncio.sleep(0.05)
            assert reporter.report_calls == 6
            assert reporter.drain_calls == 4
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())


def test_failed_report_log_is_throttled_per_minute_with_status_and_attempt(caplog):
    caplog.set_level(logging.WARNING)

    async def scenario() -> None:
        clock = FakeClock()
        reporter = _ScriptedSessionReporter([ReportOutcome(status="retry", http_status=503)] * 4)
        guard, session, delays = _make_backoff_session(reporter, clock)
        await session.start()
        try:
            for seq in range(1, 4):
                session._enqueue(make_interval(seq=seq))
            await wait_until(lambda: reporter.report_calls == 3 and len(delays) == 3)
            failure_lines = [
                record.getMessage()
                for record in caplog.records
                if "hosted interval report failed" in record.getMessage()
            ]
            assert len(failure_lines) == 1
            assert "lease_id=lease-1" in failure_lines[0]
            assert "seq=1" in failure_lines[0]
            assert "http_status=503" in failure_lines[0]
            assert "attempt=1" in failure_lines[0]
            assert "suppressed=0" in failure_lines[0]

            clock.advance(61.0)
            session._enqueue(make_interval(seq=4))
            await wait_until(lambda: len(delays) == 4)
            failure_lines = [
                record.getMessage()
                for record in caplog.records
                if "hosted interval report failed" in record.getMessage()
            ]
            assert len(failure_lines) == 2
            assert "seq=4" in failure_lines[1]
            assert "http_status=503" in failure_lines[1]
            assert "attempt=4" in failure_lines[1]
            assert "suppressed=2" in failure_lines[1]
        finally:
            reporter._report_outcomes.clear()
            await session.aclose(final=False)

    asyncio.run(scenario())


def test_failed_report_log_names_transport_exception_when_no_http_status(caplog):
    caplog.set_level(logging.WARNING)

    async def scenario() -> None:
        clock = FakeClock()
        reporter = _ScriptedSessionReporter([], raise_error=OSError("partition"))
        guard, session, delays = _make_backoff_session(reporter, clock)
        await session.start()
        try:
            session._enqueue(make_interval(seq=1))
            await wait_until(lambda: len(delays) == 1)
            failure_lines = [
                record.getMessage()
                for record in caplog.records
                if "hosted interval report failed" in record.getMessage()
            ]
            assert len(failure_lines) == 1
            assert "http_status=OSError" in failure_lines[0]
            assert "attempt=1" in failure_lines[0]
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())


def test_http_retry_outcome_carries_last_http_status():
    async def scenario() -> None:
        transport = FakeTransport()
        transport.script = [(500, b"down"), (503, b"down")]
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=2,
            transport=transport,
            sleep=FakeSleep(),
        )
        outcome = await reporter.report(make_interval(seq=1))
        assert outcome.status == "retry"
        assert outcome.http_status == 503
        assert reporter.pending_count == 1

        raising_transport = FakeTransport(
            handler=lambda *args: (_ for _ in ()).throw(OSError("down"))
        )
        raising_reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=1,
            transport=raising_transport,
            sleep=FakeSleep(),
        )
        raising_outcome = await raising_reporter.report(make_interval(seq=2))
        assert raising_outcome.status == "retry"
        assert raising_outcome.http_status is None
        assert raising_reporter.pending_count == 1

    asyncio.run(scenario())


def test_session_retains_failed_intervals_and_drain_sends_each_once_in_order():
    async def scenario() -> None:
        clock = FakeClock()
        state = {"up": False}

        def handler(method, url, headers, body):
            if state["up"]:
                return 200, b"{}"
            return 500, b"down"

        transport = FakeTransport(handler=handler)
        reporter = HttpServiceReporter(
            "https://api.test",
            "token",
            max_attempts=1,
            transport=transport,
            sleep=FakeSleep(),
        )
        guard = LeaseGuard(
            make_lease(stop_after_ms=600000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        delays: list[float] = []

        async def fake_sleep(delay: float) -> None:
            delays.append(float(delay))

        session = MeteringSession(
            guard,
            reporter,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=0.0,
            drain_timeout_s=2.0,
            retry_sleep=fake_sleep,
            retry_jitter=lambda: 1.0,
        )
        await session.start()
        try:
            session._enqueue(make_interval(seq=1))
            session._enqueue(make_interval(seq=2))
            await wait_until(lambda: reporter.pending_count == 2 and len(delays) >= 2)
            assert delays[:2] == [0.25, 0.5]
            state["up"] = True
            await session.aclose(final=False)
        finally:
            await session.aclose(final=False)
        assert reporter.pending_count == 0
        successful = transport.successful_interval_bodies()
        assert [json.loads(body.decode("utf-8"))["seq"] for body in successful] == [1, 2]
        seq1_bodies = {
            call[3]
            for call in transport.interval_calls()
            if json.loads(call[3].decode("utf-8"))["seq"] == 1
        }
        assert len(seq1_bodies) == 1

    asyncio.run(scenario())


def test_aclose_drains_immediately_during_retry_backoff_sleep():
    async def scenario() -> None:
        clock = FakeClock()
        reporter = _ScriptedSessionReporter(
            [ReportOutcome(status="retry", http_status=500)],
            drain_outcome=ReportOutcome(status="ack"),
        )
        # The drain outcome is consulted only after the backoff; aclose
        # must drain on its own while the backoff sleep is still pending.
        entered = asyncio.Event()
        sleep_completed = False

        async def blocking_sleep(delay: float) -> None:
            nonlocal sleep_completed
            entered.set()
            await asyncio.sleep(30.0)
            sleep_completed = True

        guard, session, _delays = _make_backoff_session(
            reporter, clock, retry_sleep=blocking_sleep, drain_timeout_s=2.0
        )
        await session.start()
        session._enqueue(make_interval(seq=1))
        await wait_until(lambda: entered.is_set() and reporter.report_calls == 1)
        started = time.monotonic()
        await asyncio.wait_for(session.aclose(final=False), timeout=5.0)
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert reporter.drain_calls >= 1
        assert reporter.pending_count == 0
        assert session.pending_count == 0
        assert sleep_completed is False

    asyncio.run(scenario())


def _make_caller_presence_accumulator(clock: FakeClock, **overrides):
    emitted: list[MeterInterval] = []
    guard = LeaseGuard(
        make_lease(expires_at_unix_ms=1700003600000, stop_after_ms=3600000),
        enabled=True,
        clock=clock.monotonic,
        wall=clock.wall_time,
    )
    params = {
        "frame_s": 0.04,
        "report_interval_s": 3600.0,
        "clock": clock.monotonic,
        "wall": clock.wall_time,
        "emit": emitted.append,
    }
    params.update(overrides)
    return IntervalAccumulator(guard, **params), emitted


def test_caller_cut_at_3s_counts_all_speech_and_resumes():
    clock = FakeClock()
    accumulator, _emitted = _make_caller_presence_accumulator(clock)
    assert accumulator.caller_disconnect_grace_s == DEFAULT_CALLER_DISCONNECT_GRACE_S == 5.0
    assert accumulator.caller_gone_end_s == DEFAULT_CALLER_GONE_END_S == 60.0
    assert accumulator.caller_connected is True
    for _ in range(3):
        _record_speech_chunk(accumulator, clock)
    accumulator.set_caller_connected(False)
    for _ in range(3):
        _record_speech_chunk(accumulator, clock)
    assert accumulator.caller_disconnected_s == pytest.approx(3.0)
    accumulator.set_caller_connected(True)
    assert accumulator.caller_disconnected_s is None
    for _ in range(2):
        _record_speech_chunk(accumulator, clock)
    assert accumulator.total_speaking_s == pytest.approx(8.0)
    assert accumulator.total_served_s == pytest.approx(8.0)


def test_caller_cut_at_20s_freezes_speech_after_grace_and_resumes():
    clock = FakeClock()
    accumulator, _emitted = _make_caller_presence_accumulator(clock)
    for _ in range(2):
        _record_speech_chunk(accumulator, clock)
    accumulator.set_caller_connected(False)
    # A repeated disconnect report must not restart the absence clock.
    _record_speech_chunk(accumulator, clock)
    accumulator.set_caller_connected(False)
    for _ in range(19):
        _record_speech_chunk(accumulator, clock)
    assert accumulator.caller_disconnected_s == pytest.approx(20.0)
    assert accumulator.caller_gone_timed_out() is False
    # Connected and grace speech: 2s before the drop plus the first 5s
    # of the drop. The remaining 15s is served but not speaking.
    assert accumulator.total_speaking_s == pytest.approx(7.0)
    assert accumulator.total_served_s == pytest.approx(22.0)
    accumulator.set_caller_connected(True)
    for _ in range(3):
        _record_speech_chunk(accumulator, clock)
    assert accumulator.total_speaking_s == pytest.approx(10.0)
    assert accumulator.total_served_s == pytest.approx(25.0)


def test_caller_presence_parameters_override_and_validate():
    clock = FakeClock()
    accumulator, _emitted = _make_caller_presence_accumulator(
        clock, caller_disconnect_grace_s=2.0, caller_gone_end_s=30.0
    )
    accumulator.set_caller_connected(False)
    for _ in range(5):
        _record_speech_chunk(accumulator, clock)
    assert accumulator.total_speaking_s == pytest.approx(2.0)
    assert accumulator.caller_gone_timed_out() is False
    clock.advance(25.0)
    assert accumulator.caller_gone_timed_out() is True
    with pytest.raises(ValueError):
        _make_caller_presence_accumulator(clock, caller_disconnect_grace_s=-1.0)
    with pytest.raises(ValueError):
        _make_caller_presence_accumulator(clock, caller_gone_end_s=-1.0)


def test_caller_gone_90s_cut_auto_ends_at_60s_with_seq_continuity():
    async def scenario() -> None:
        clock = FakeClock(mono=1000.0, wall_s=1700000000.0)
        reasons: list[StopReason] = []
        reported: list[MeterInterval] = []

        class CapturingReporter:
            async def report(self, interval):
                reported.append(interval)
                return ReportOutcome(status="ack")

            async def renew(self, lease, **kwargs):
                return None

        guard = LeaseGuard(
            make_lease(expires_at_unix_ms=1700003600000, stop_after_ms=3600000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
            on_stop=reasons.append,
        )
        session = MeteringSession(
            guard,
            CapturingReporter(),
            report_interval_s=1.0,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            renew_before_s=3.0,
            drain_timeout_s=0.5,
        )
        assert session.accumulator.caller_disconnect_grace_s == 5.0
        assert session.accumulator.caller_gone_end_s == 60.0
        await session.start()
        try:
            session.set_caller_connected(False)
            stopped_after_chunks: int | None = None
            for chunk in range(90):
                _record_speech_chunk(session, clock)
                await asyncio.sleep(0.01)
                if guard.stop_reason is not None:
                    stopped_after_chunks = chunk + 1
                    break
            await wait_until(lambda: guard.stop_reason is StopReason.CALLER_DISCONNECTED_TIMEOUT)
            if stopped_after_chunks is None:
                stopped_after_chunks = 90
            # The watchdog fires once the fake clock passes 60s of
            # continuous absence, well before the 90s cut would end.
            assert 58 <= stopped_after_chunks <= 65
            assert reasons == [StopReason.CALLER_DISCONNECTED_TIMEOUT]
            assert session.record_frame(speech=True, idle=False) is False
            speaking_at_stop = session.accumulator.total_speaking_s
            # Only the 5s grace after the drop counted.
            assert speaking_at_stop == pytest.approx(5.0)
            assert session.accumulator.total_speaking_s == pytest.approx(5.0)
            assert session.accumulator.caller_gone_timed_out() is True
        finally:
            await session.aclose(final=True)
        seqs = [interval.seq for interval in reported]
        assert seqs == list(range(1, len(seqs) + 1))
        assert sum(interval.speaking_ms for interval in reported) == pytest.approx(
            speaking_at_stop * 1000, abs=1.0
        )
        assert all(interval.speaking_ms == 0 for interval in reported if interval.seq > 5)
        assert sum(interval.served_ms for interval in reported) >= 58000
        # A second final flush emits nothing, so no interval can be
        # double counted by replaying the flush path.
        emitted_after_close = session.stats["intervals_emitted"]
        assert session.flush(final=True) is None or (
            session.stats["intervals_emitted"] == emitted_after_close
        )

    asyncio.run(scenario())


def test_caller_reconnect_before_gone_clears_watchdog_timer():
    async def scenario() -> None:
        clock = FakeClock(mono=1000.0, wall_s=1700000000.0)

        class AckReporter:
            async def report(self, interval):
                return ReportOutcome(status="ack")

            async def renew(self, lease, **kwargs):
                return None

        guard = LeaseGuard(
            make_lease(expires_at_unix_ms=1700003600000, stop_after_ms=3600000),
            enabled=True,
            clock=clock.monotonic,
            wall=clock.wall_time,
        )
        session = MeteringSession(
            guard,
            AckReporter(),
            report_interval_s=3600.0,
            frame_s=0.04,
            clock=clock.monotonic,
            wall=clock.wall_time,
            poll_s=0.01,
            drain_timeout_s=0.5,
        )
        await session.start()
        try:
            session.set_caller_connected(False)
            clock.advance(30.0)
            session.set_caller_connected(True)
            clock.advance(45.0)
            await asyncio.sleep(0.1)
            assert guard.stop_reason is None
            assert session.accumulator.caller_gone_timed_out() is False
            # A fresh drop starts a fresh 60s absence clock.
            session.set_caller_connected(False)
            clock.advance(59.0)
            await asyncio.sleep(0.05)
            assert guard.stop_reason is None
            clock.advance(2.0)
            await wait_until(lambda: guard.stop_reason is StopReason.CALLER_DISCONNECTED_TIMEOUT)
        finally:
            await session.aclose(final=False)

    asyncio.run(scenario())
