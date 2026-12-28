"""Hosted lease metering for LiveKit media owners.

Hosted metering is default off: it runs only when hosted billing is
enabled in `LingospeakAvatarConfig` (or by the
`LINGOSPEAK_HOSTED_BILLING` environment name) with a hosted lease and
a reporter. The module uses only the standard library, so synthetic
stages can run under any Python 3.11 or newer interpreter without
LiveKit imports.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import random
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypeGuard, cast, runtime_checkable
from urllib.parse import urlsplit

from .version import __version__ as _PACKAGE_VERSION

__all__ = [
    "HostedLease",
    "StopReason",
    "LeaseRejected",
    "LeaseGuard",
    "MeterInterval",
    "ReportOutcome",
    "IntervalReporter",
    "NullReporter",
    "HttpServiceReporter",
    "IntervalAccumulator",
    "MeteringSession",
    "METER_ENVELOPE_V2",
    "USER_AGENT",
    "DEFAULT_REPORT_INTERVAL_S",
    "DEFAULT_CALLER_DISCONNECT_GRACE_S",
    "DEFAULT_CALLER_GONE_END_S",
    "retry_backoff_delay_s",
    "path_digest",
    "sha256_digest",
]

log = logging.getLogger(__name__)

METER_ENVELOPE_V2: int = 2

USER_AGENT: str = f"livekit-plugins-lingospeak/{_PACKAGE_VERSION} (+https://lingospeak.ai)"

DEFAULT_REPORT_INTERVAL_S: float = 5.0

DEFAULT_CALLER_DISCONNECT_GRACE_S: float = 5.0

DEFAULT_CALLER_GONE_END_S: float = 60.0

REPORT_RETRY_INITIAL_DELAY_S: float = 0.25

REPORT_RETRY_MAX_DELAY_S: float = 30.0

REPORT_FAILURE_LOG_INTERVAL_S: float = 60.0


def retry_backoff_delay_s(consecutive_failures: int, jitter_factor: float) -> float:
    """Pause before the next retry after `consecutive_failures` failures.

    The base delay starts at 0.25s and doubles per consecutive failure,
    capped at 30s, scaled by `jitter_factor` (1.0 is no jitter; the
    session default draws uniformly from 0.75 to 1.25) and capped again
    at 30s so jitter never exceeds the cap."""
    failures = max(0, int(consecutive_failures))
    if failures >= 7:
        base = REPORT_RETRY_MAX_DELAY_S
    else:
        base = REPORT_RETRY_INITIAL_DELAY_S * (2.0**failures)
    return min(REPORT_RETRY_MAX_DELAY_S, max(0.0, base * float(jitter_factor)))


class StopReason(str, Enum):
    """Why hosted metering stopped (or was asked to stop)."""

    EXPIRED = "expired"
    REVOKED = "revoked"
    STALE_FENCE = "stale_fence"
    TERMINAL = "terminal"
    INSUFFICIENT = "insufficient_balance"
    FORBIDDEN = "forbidden"
    UNAUTHENTICATED = "unauthenticated"
    NO_LEASE = "no_lease"
    STOPPED = "stopped"
    CALLER_DISCONNECTED_TIMEOUT = "caller_disconnected_timeout"


_ERROR_CODE_REASONS = {
    "ERR_STALE_FENCE": StopReason.STALE_FENCE,
    "ERR_LEASE_TERMINAL": StopReason.TERMINAL,
    "ERR_INSUFFICIENT_BALANCE": StopReason.INSUFFICIENT,
    "ERR_FORBIDDEN": StopReason.FORBIDDEN,
    "ERR_UNAUTHENTICATED": StopReason.UNAUTHENTICATED,
    "ERR_EXPIRED": StopReason.EXPIRED,
    "ERR_REVOKED": StopReason.REVOKED,
    "ERR_NO_LEASE": StopReason.NO_LEASE,
    "ERR_STOPPED": StopReason.STOPPED,
}


def _to_stop_reason(value: object) -> StopReason:
    if isinstance(value, StopReason):
        return value
    if isinstance(value, str):
        mapped = _ERROR_CODE_REASONS.get(value) or _ERROR_CODE_REASONS.get(value.upper())
        if mapped is not None:
            return mapped
        try:
            return StopReason(value)
        except ValueError:
            pass
        suffix = value.rsplit(".", 1)[-1]
        try:
            return StopReason[suffix]
        except KeyError:
            pass
        try:
            return StopReason[suffix.lower()]
        except (KeyError, ValueError):
            pass
        try:
            return StopReason[suffix.upper()]
        except (KeyError, ValueError):
            pass
    return StopReason.STOPPED


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_loopback_host(host: str) -> bool:
    candidate = host.strip().lower()
    if candidate == "localhost" or candidate.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _validate_service_base_url(base_url: object) -> str:
    text = str(base_url or "").strip()
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    try:
        hostname = parsed.hostname
        _port = parsed.port
    except ValueError as exc:
        raise ValueError("hosted billing service URL is invalid") from exc
    if scheme not in ("https", "http") or not hostname:
        raise ValueError("hosted billing service URL must be an absolute https URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("hosted billing service URL must not embed credentials")
    if scheme == "http" and not _is_loopback_host(hostname):
        raise ValueError(
            "hosted billing service URL must use https (http is allowed only on loopback)"
        )
    return text.rstrip("/")


class _StripAuthorizationOnRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Drops Authorization on cross-host redirects and https downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is None:
            return None
        old = urlsplit(req.full_url)
        target = urlsplit(newurl)
        cross_host = (old.hostname or "").lower() != (target.hostname or "").lower()
        downgrade = old.scheme.lower() == "https" and target.scheme.lower() != "https"
        if cross_host or downgrade:
            for header_map in (new_request.headers, new_request.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() == "authorization":
                        del header_map[key]
        return new_request


def _optional_string(data: Mapping, key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _parse_optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _parse_epoch_ms(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            pass
        iso = text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(round(parsed.timestamp() * 1000))
    return None


def _lease_expires_ms(data: Mapping) -> int | None:
    for key in ("expires_at_unix_ms", "expires_at_ms", "expires_at"):
        if key in data and data[key] is not None:
            parsed = _parse_epoch_ms(data[key])
            if parsed is not None:
                return parsed
    return None


def _parse_json_object(body: object) -> dict | None:
    if body is None:
        return None
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(body, str):
        text = body
    else:
        return None
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        return data
    return None


def _extract_error_code(data: dict | None) -> str | None:
    if not data:
        return None
    candidates: list[str] = []
    error = data.get("error")
    if isinstance(error, dict):
        for key in ("code", "error_code", "errorCode", "type"):
            value = error.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)
    elif isinstance(error, str) and error:
        candidates.append(error)
    for key in ("error_code", "code", "errorCode"):
        value = data.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    # The service envelope carries both `type` and `code`; a known ERR_*
    # code in either field wins over an unrecognised value in the other.
    for candidate in candidates:
        if candidate.upper() in _ERROR_CODE_REASONS:
            return candidate
    return candidates[0] if candidates else None


def _stop_reason_from_body(body: object) -> StopReason:
    code = _extract_error_code(_parse_json_object(body))
    if code is None:
        return StopReason.STOPPED
    return _to_stop_reason(code)


def _payload_fields(data: dict) -> dict:
    nested = data.get("lease")
    if isinstance(nested, dict):
        merged = dict(nested)
        for key, value in data.items():
            if key != "lease":
                merged[key] = value
        return merged
    return data


def _pending_count_of(reporter: object) -> int:
    value = getattr(reporter, "pending_count", None)
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if callable(value):
        try:
            value = value()
        except Exception:
            return 0
        if asyncio.iscoroutine(value):
            value.close()
            return 0
    try:
        return int(cast("int | float | str | bytes", value))
    except (TypeError, ValueError):
        return 0


def _reporter_dropped(reporter: object) -> int | None:
    try:
        value = getattr(reporter, "dropped", None)
    except Exception:
        return None
    if isinstance(value, bool) or value is None:
        return None
    if callable(value):
        try:
            value = value()
        except Exception:
            return None
        if asyncio.iscoroutine(value):
            value.close()
            return None
    try:
        return int(cast("int | float | str | bytes", value))
    except (TypeError, ValueError):
        return None


async def _maybe_await(value: object) -> object:
    if inspect.isawaitable(value):
        return await value
    return value


class LeaseRejected(Exception):
    """Raised when the service refuses a lease renewal with a stop status."""

    def __init__(
        self, reason: StopReason | str = StopReason.STOPPED, message: str | None = None
    ) -> None:
        """`reason` (a `StopReason` or a string form) is coerced to a
        `StopReason` and kept on `.reason`; `message` defaults to the
        reason's value."""
        resolved = _to_stop_reason(reason)
        self.reason: StopReason = resolved
        super().__init__(message if message is not None else resolved.value)


@dataclasses.dataclass(frozen=True)
class HostedLease:
    """One hosted lease claim: identity, fencing epoch/fence, and budget
    expiry fields. Frozen; build renewals with `dataclasses.replace`."""

    lease_id: str
    epoch: int
    fence: int
    room: str = ""
    session_id: str = ""
    worker_id: str = ""
    dispatch_job_id: str = ""
    rate_revision: str = ""
    expires_at_unix_ms: int | None = None
    stop_after_ms: int | None = None
    correlation_id: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HostedLease:
        """Build a lease from a mapping. Unknown keys are ignored.

        Required fields are lease_id as a non-empty string and epoch and
        fence as integers. Bad or missing required fields raise ValueError.
        """
        if not isinstance(data, Mapping):
            raise ValueError("hosted lease data must be a mapping")
        lease_id = data.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            raise ValueError("hosted lease requires a non-empty lease_id")
        epoch = data.get("epoch")
        fence = data.get("fence")
        if not _is_int(epoch) or not _is_int(fence):
            raise ValueError("hosted lease requires integer epoch and fence")
        if int(epoch) < 0 or int(fence) < 0:
            raise ValueError("hosted lease epoch and fence must be non-negative")
        return cls(
            lease_id=lease_id,
            epoch=int(epoch),
            fence=int(fence),
            room=_optional_string(data, "room"),
            session_id=_optional_string(data, "session_id"),
            worker_id=_optional_string(data, "worker_id"),
            dispatch_job_id=_optional_string(data, "dispatch_job_id"),
            rate_revision=_optional_string(data, "rate_revision"),
            expires_at_unix_ms=_lease_expires_ms(data),
            stop_after_ms=_parse_optional_int(data.get("stop_after_ms")),
            correlation_id=_optional_string(data, "correlation_id"),
        )


class LeaseGuard:
    """Tracks lease validity and the primary monotonic deadline."""

    def __init__(
        self,
        lease: HostedLease | None = None,
        *,
        enabled: bool = False,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        on_stop: Callable[[StopReason], None] | None = None,
    ) -> None:
        """Tracks `lease` validity against a monotonic deadline derived
        from its budget fields; inert unless `enabled`.

        `clock`/`wall` return monotonic/wall-clock seconds. `on_stop`
        fires once, with the `StopReason`, when the lease first stops
        (see `check` and `stop`); callback exceptions are logged, not
        raised.
        """
        self.lease = lease
        self.enabled = bool(enabled)
        self.clock = clock
        self.wall = wall
        self.on_stop = on_stop
        self.stop_reason: StopReason | None = None
        self._deadline: float | None = None
        if lease is not None:
            self._deadline = self._compute_deadline(lease, self.clock())

    def _compute_deadline(self, lease: HostedLease, receipt_mono: float) -> float:
        candidates: list[float] = []
        stop_after_ms = getattr(lease, "stop_after_ms", None)
        if stop_after_ms is not None:
            try:
                candidates.append(float(receipt_mono) + float(stop_after_ms) / 1000.0)
            except (TypeError, ValueError):
                pass
        expires_at_unix_ms = getattr(lease, "expires_at_unix_ms", None)
        if expires_at_unix_ms is not None:
            try:
                candidates.append(
                    float(receipt_mono) + (float(expires_at_unix_ms) / 1000.0 - float(self.wall()))
                )
            except (TypeError, ValueError):
                pass
        if candidates:
            return min(candidates)
        return float(receipt_mono)

    @property
    def deadline(self) -> float | None:
        """The monotonic deadline, or `None` when metering is disabled."""
        if not self.enabled:
            return None
        return self._deadline

    @property
    def expected_expires_at_ms(self) -> int | None:
        """Expiry the next renewal must expect: claim expiry, then the latest accepted extension."""
        if self.lease is None:
            return None
        value = getattr(self.lease, "expires_at_unix_ms", None)
        return int(value) if _is_int(value) else None

    def is_valid(self) -> bool:
        """Return validity without firing the stop callback."""
        if not self.enabled:
            return True
        if self.stop_reason is not None:
            return False
        if self.lease is None:
            return False
        if self._deadline is None:
            return False
        return self.clock() < self._deadline

    def _fire_stop(self, reason: StopReason) -> None:
        callback = self.on_stop
        if callback is None:
            return
        try:
            callback(reason)
        except Exception:
            log.warning("hosted lease stop callback failed reason=%s", reason.value)

    def check(self) -> bool:
        """Returns whether the lease is valid right now.

        On the first transition to invalid, records the stop reason
        (`NO_LEASE` with no lease, otherwise `EXPIRED`) and fires
        `on_stop` once; later calls just return `False`."""
        if self.is_valid():
            return True
        if self.stop_reason is not None:
            return False
        reason = StopReason.NO_LEASE if self.lease is None else StopReason.EXPIRED
        self.stop_reason = reason
        self._fire_stop(reason)
        return False

    def stop(self, reason: StopReason | str) -> bool:
        """Stops the guard with `reason` (a `StopReason` or string form,
        coerced). Returns `True` only for the first stop, which fires
        `on_stop`; later calls return `False` and change nothing."""
        if self.stop_reason is not None:
            return False
        resolved = _to_stop_reason(reason)
        self.stop_reason = resolved
        self._fire_stop(resolved)
        return True

    def accept_renewal(self, new_lease: HostedLease) -> bool:
        """Adopts `new_lease` when it continues this lease with an
        advanced budget, returning whether it was adopted.

        A disabled guard returns `True` without adopting. Otherwise the lease id and
        epoch must match, the fence must not go backwards, and the
        budget must advance: a later expiry than the current one, or,
        when neither lease has an expiry, a larger fence. A renewal
        with no correlation id inherits the current lease's. A stopped
        or expired guard adopts nothing."""
        if not self.enabled:
            return True
        if self.stop_reason is not None:
            return False
        if not self.check():
            return False
        if new_lease is None or self.lease is None:
            return False
        if getattr(new_lease, "lease_id", None) != self.lease.lease_id:
            return False
        if getattr(new_lease, "epoch", None) != self.lease.epoch:
            return False
        try:
            new_fence = int(getattr(new_lease, "fence"))
            current_fence = int(getattr(self.lease, "fence"))
        except (TypeError, ValueError):
            return False
        if new_fence < current_fence:
            return False
        current_expires = getattr(self.lease, "expires_at_unix_ms", None)
        if not _is_int(current_expires):
            current_expires = None
        new_expires = getattr(new_lease, "expires_at_unix_ms", None)
        if not _is_int(new_expires):
            new_expires = None
        if current_expires is not None and new_expires is None:
            return False
        if current_expires is not None and new_expires is not None:
            if int(new_expires) <= int(current_expires):
                return False
        elif current_expires is None and new_expires is None:
            if new_fence <= current_fence:
                return False
        if not getattr(new_lease, "correlation_id", "") and getattr(
            self.lease, "correlation_id", ""
        ):
            new_lease = dataclasses.replace(new_lease, correlation_id=self.lease.correlation_id)
        receipt_mono = self.clock()
        self.lease = new_lease
        self._deadline = self._compute_deadline(new_lease, receipt_mono)
        return True

    def remaining_s(self) -> float | None:
        """Seconds until the deadline, never below 0; `None` when
        metering is disabled."""
        if not self.enabled:
            return None
        if self._deadline is None:
            return 0.0
        return max(0.0, self._deadline - float(self.clock()))


def sha256_digest(data: bytes) -> str:
    """Returns the ``sha256:<hex>`` digest of ``data``."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def path_digest(path: str | Path) -> str:
    """Returns the ``sha256:`` digest of a file, or of a directory tree.

    Directory digests hash each file's relative path and content digest in
    sorted order, so the result is stable across machines. A missing path
    returns ``""`` (unknown), never a digest of nothing.
    """
    root = Path(path)
    if root.is_file():
        digest = hashlib.sha256()
        with root.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()
    if root.is_dir():
        digest = hashlib.sha256()
        for candidate in sorted(p for p in root.rglob("*") if p.is_file()):
            relative = candidate.relative_to(root).as_posix()
            digest.update(f"{relative}\0{path_digest(candidate)}\n".encode("utf-8"))
        return "sha256:" + digest.hexdigest()
    return ""


@dataclasses.dataclass(frozen=True)
class MeterInterval:
    """One metered usage interval envelope: v1 fields, plus v2 run
    identity fields when the resolved envelope version is 2 or more
    (see `resolved_envelope_version`)."""

    lease_id: str = ""
    epoch: int = 0
    fence: int = 0
    seq: int = 0
    served_ms: int = 0
    speaking_ms: int = 0
    worker_id: str = ""
    room: str = ""
    dispatch_job_id: str = ""
    rate_revision: str = ""
    occurred_at_ms: int = 0
    monotonic_ms: int = 0
    final: bool = False
    envelope_version: int = 1
    run_id: str = ""
    run_digest: str = ""
    scenario_digest: str = ""
    helper_digest: str = ""
    avatar_digest: str = ""
    frame_seq: int = 0
    frame_monotonic_ms: int = 0

    def _v2_identity_present(self) -> bool:
        return bool(
            self.run_id
            or self.run_digest
            or self.scenario_digest
            or self.helper_digest
            or self.avatar_digest
        )

    def resolved_envelope_version(self) -> int:
        """The `envelope_version` when it is an integer of at least 2,
        else 2 when any v2 identity field is set, else 1."""
        if _is_int(self.envelope_version) and self.envelope_version >= METER_ENVELOPE_V2:
            return int(self.envelope_version)
        if self._v2_identity_present():
            return METER_ENVELOPE_V2
        return 1

    def envelope(self) -> dict[str, Any]:
        """The wire envelope mapping: v1 fields always, v2 identity
        fields only when the resolved version is 2 or more."""
        data = {
            "lease_id": self.lease_id,
            "epoch": self.epoch,
            "fence": self.fence,
            "seq": self.seq,
            "served_ms": self.served_ms,
            "speaking_ms": self.speaking_ms,
            "worker_id": self.worker_id,
            "room": self.room,
            "dispatch_job_id": self.dispatch_job_id,
            "rate_revision": self.rate_revision,
            "occurred_at_ms": self.occurred_at_ms,
            "monotonic_ms": self.monotonic_ms,
            "final": self.final,
        }
        version = self.resolved_envelope_version()
        if version >= METER_ENVELOPE_V2:
            data.update(
                {
                    "envelope_version": version,
                    "run_id": self.run_id,
                    "run_digest": self.run_digest,
                    "scenario_digest": self.scenario_digest,
                    "helper_digest": self.helper_digest,
                    "avatar_digest": self.avatar_digest,
                    "frame_seq": self.frame_seq,
                    "frame_monotonic_ms": self.frame_monotonic_ms,
                }
            )
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MeterInterval:
        """Build an interval from a v1 or v2 envelope mapping.

        Unknown keys are ignored. A pre-v2 envelope (no v2 keys) parses
        with version 1 and default v2 fields, so it re-emits identically.
        Wrong-typed optional fields fall back to their defaults.
        """
        if not isinstance(data, Mapping):
            raise ValueError("meter interval data must be a mapping")
        version = _parse_optional_int(data.get("envelope_version"))
        if version is None:
            v2_keys = (
                "run_id",
                "run_digest",
                "scenario_digest",
                "helper_digest",
                "avatar_digest",
                "frame_seq",
                "frame_monotonic_ms",
            )
            version = METER_ENVELOPE_V2 if any(key in data for key in v2_keys) else 1

        def _int(key: str) -> int:
            return _parse_optional_int(data.get(key)) or 0

        for key in (
            "epoch",
            "fence",
            "seq",
            "served_ms",
            "speaking_ms",
            "occurred_at_ms",
            "monotonic_ms",
            "frame_seq",
            "frame_monotonic_ms",
        ):
            if _int(key) < 0:
                raise ValueError(f"meter interval {key} must be non-negative")
        if version is not None and int(version) < 0:
            raise ValueError("meter interval envelope_version must be non-negative")

        return cls(
            lease_id=_optional_string(data, "lease_id"),
            epoch=_int("epoch"),
            fence=_int("fence"),
            seq=_int("seq"),
            served_ms=_int("served_ms"),
            speaking_ms=_int("speaking_ms"),
            worker_id=_optional_string(data, "worker_id"),
            room=_optional_string(data, "room"),
            dispatch_job_id=_optional_string(data, "dispatch_job_id"),
            rate_revision=_optional_string(data, "rate_revision"),
            occurred_at_ms=_int("occurred_at_ms"),
            monotonic_ms=_int("monotonic_ms"),
            final=data.get("final") is True,
            envelope_version=int(version),
            run_id=_optional_string(data, "run_id"),
            run_digest=_optional_string(data, "run_digest"),
            scenario_digest=_optional_string(data, "scenario_digest"),
            helper_digest=_optional_string(data, "helper_digest"),
            avatar_digest=_optional_string(data, "avatar_digest"),
            frame_seq=_int("frame_seq"),
            frame_monotonic_ms=_int("frame_monotonic_ms"),
        )

    def payload_hash(self) -> str:
        """SHA-256 hex digest of the canonical JSON envelope (no
        `sha256:` prefix)."""
        canonical = json.dumps(self.envelope(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclasses.dataclass
class ReportOutcome:
    """One report attempt's outcome: `status` is `ack`, `retry` or
    `stop`; `reason` carries the stop reason's value on `stop`; `lease`
    carries any lease returned with an `ack`; `http_status` carries the
    last HTTP status seen when `status` is `retry` (`None` when the
    transport raised instead of answering)."""

    status: str
    reason: str = ""
    lease: HostedLease | None = None
    http_status: int | None = None


@runtime_checkable
class IntervalReporter(Protocol):
    """Reporter contract for meter intervals and lease renewals.

    A retry outcome means the reporter retains the identical envelope
    internally and resends it on the next report or drain call without
    appending a duplicate.
    """

    async def report(self, interval: MeterInterval) -> ReportOutcome:
        """Sends one interval and returns its outcome (`ack`, `retry`
        or `stop`). A `retry` outcome means the identical envelope is
        retained and resent on the next report or drain, never
        duplicated."""
        ...

    async def renew(
        self,
        lease: HostedLease,
        *,
        expected_expires_at_ms: int | None = None,
        remaining_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> HostedLease | None:
        """Returns an advanced lease, or `None` when no renewal is
        available yet. Implementations may raise `LeaseRejected` on a
        stop answer."""
        ...


class NullReporter:
    """Reporter that accepts everything and never renews."""

    async def report(self, interval: MeterInterval) -> ReportOutcome:
        """Always returns an `ack` outcome without sending anything."""
        return ReportOutcome(status="ack")

    async def renew(
        self,
        lease: HostedLease,
        *,
        expected_expires_at_ms: int | None = None,
        remaining_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> HostedLease | None:
        """Always returns `None`."""
        return None


class HttpServiceReporter:
    """HTTP reporter for hosted intervals and lease renewals.

    The bearer token authenticates this reporter process to the billing
    service. It is not scoped to a lease. When a per-lease report key
    (base64, delivered only inside the claim at worker bind) is supplied,
    each interval and renewal body is additionally signed with
    HMAC-SHA256 over its canonical bytes and sent as
    `X-Lingospeak-Signature: v1=<hex>`, which scopes the report to the
    lease the key was issued for. The base
    URL must use https, except http on a loopback host for local tests
    and development. Pending intervals are retained and retried in
    order; when the pending bound is reached, reporting fails closed
    with a stop outcome instead of dropping the oldest interval.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 5.0,
        max_attempts: int = 3,
        backoff_s: float = 0.25,
        transport: Callable[
            [str, str, dict[str, str], bytes, float],
            tuple[int, bytes] | Awaitable[tuple[int, bytes]],
        ]
        | None = None,
        pending_max: int = 240,
        sleep: Callable[[float], Awaitable[None] | None] | None = None,
        report_key: str | None = None,
    ) -> None:
        """Starts the reporter for `base_url` with bearer `token`.

        `timeout_s` (default 5.0) bounds each request, `max_attempts`
        (default 3) bounds sends per interval with `backoff_s`
        (default 0.25) exponential backoff between them, and
        `pending_max` (default 240) bounds retained intervals before
        reporting fails closed with a stop outcome. `transport` and
        `sleep` are injectable seams for tests; the default transport
        is urllib. `report_key` is the optional per-lease base64
        signing key (see the class docstring). Raises `ValueError`
        for a non-https (or non-loopback http) base URL, an invalid
        `report_key`, or a `pending_max` below 1.
        """
        self.base_url = _validate_service_base_url(base_url)
        self._token = token
        self._report_key: bytes | None = None
        if report_key:
            try:
                decoded = base64.b64decode(report_key, validate=True)
            except ValueError:
                raise ValueError("report_key must be valid base64") from None
            if not decoded:
                raise ValueError("report_key must be valid base64")
            self._report_key = decoded
        self.timeout_s = float(timeout_s)
        self.max_attempts = int(max_attempts)
        self.backoff_s = float(backoff_s)
        self.pending_max = int(pending_max)
        if self.pending_max < 1:
            raise ValueError("hosted interval pending_max must be at least 1")
        self._transport = transport
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._pending: collections.deque[MeterInterval] = collections.deque()
        self.dropped = 0
        self._lock = asyncio.Lock()
        self._renew_lock = asyncio.Lock()
        self._renew_cache_key: tuple[str, str] | None = None
        self._renew_cached_lease: HostedLease | None = None
        self._renew_cached_reason: StopReason | None = None

    @property
    def pending_count(self) -> int:
        """Intervals retained for retry."""
        return len(self._pending)

    def _signature_header(self, body: bytes) -> str | None:
        if self._report_key is None:
            return None
        return "v1=" + hmac.new(self._report_key, body, hashlib.sha256).hexdigest()

    @staticmethod
    def _urllib_transport(
        method: str, url: str, headers: dict, body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            opener = urllib.request.build_opener(_StripAuthorizationOnRedirectHandler())
            with opener.open(request, timeout=timeout) as response:
                return int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            return int(exc.code), payload or b""

    async def _call_transport(
        self, method: str, url: str, headers: dict, body: bytes, timeout: float | None = None
    ) -> tuple[int, bytes]:
        effective_timeout = self.timeout_s if timeout is None else float(timeout)
        headers = {**headers, "User-Agent": USER_AGENT}
        if self._transport is None:
            return await asyncio.to_thread(
                self._urllib_transport, method, url, headers, body, effective_timeout
            )
        result = self._transport(method, url, headers, body, effective_timeout)
        result = await _maybe_await(result)
        status, payload = cast("tuple[Any, Any]", result)
        return int(status), payload

    async def _sleep_delay(self, delay: float) -> None:
        await _maybe_await(self._sleep(delay))

    def _lease_from_interval_ack(self, interval: MeterInterval, body: object) -> HostedLease | None:
        parsed = _parse_json_object(body)
        if parsed is None:
            return None
        data = _payload_fields(parsed)
        budget_keys = (
            "expires_at_unix_ms",
            "expires_at_ms",
            "expires_at",
            "stop_after_ms",
            "fence",
        )
        if not any(key in data for key in budget_keys):
            return None
        if "epoch" in data and data["epoch"] != interval.epoch:
            return None
        for field in ("worker_id", "room", "dispatch_job_id", "rate_revision"):
            if field in data and _optional_string(data, field) != getattr(interval, field):
                return None
        merged: dict = {
            "lease_id": interval.lease_id,
            "epoch": interval.epoch,
            "fence": interval.fence,
            "room": interval.room,
            "worker_id": interval.worker_id,
            "dispatch_job_id": interval.dispatch_job_id,
            "rate_revision": interval.rate_revision,
        }
        merged.update(data)
        try:
            return HostedLease.from_dict(merged)
        except (ValueError, TypeError):
            return None

    async def _send_interval_once(
        self, interval: MeterInterval, url: str, headers: dict, body: bytes
    ) -> tuple[ReportOutcome | None, int | None]:
        status, response_body = await self._call_transport("POST", url, headers, body)
        if status is None or status == 429 or status >= 500:
            return None, status
        if 200 <= status < 300:
            return ReportOutcome(
                status="ack", lease=self._lease_from_interval_ack(interval, response_body)
            ), status
        if status == 409:
            reason = _stop_reason_from_body(response_body)
        elif status == 402:
            reason = StopReason.INSUFFICIENT
        elif status == 403:
            reason = StopReason.FORBIDDEN
        elif status == 401:
            reason = StopReason.UNAUTHENTICATED
        else:
            reason = StopReason.STOPPED
            if 400 <= status < 500:
                log.warning(
                    "hosted interval rejected lease_id=%s seq=%s status=%s",
                    interval.lease_id,
                    interval.seq,
                    status,
                )
        return ReportOutcome(status="stop", reason=reason.value), status

    async def _send_interval(self, interval: MeterInterval, attempts: int) -> ReportOutcome:
        attempts = max(1, int(attempts))
        url = f"{self.base_url}/v1/service/hosted/intervals"
        last_status: int | None = None
        for attempt in range(attempts):
            try:
                body = json.dumps(
                    interval.envelope(), sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                headers = {
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": f"hosted:{interval.lease_id}:{interval.epoch}:{interval.seq}",
                }
                signature = self._signature_header(body)
                if signature is not None:
                    headers["X-Lingospeak-Signature"] = signature
                outcome, last_status = await self._send_interval_once(interval, url, headers, body)
            except asyncio.CancelledError:
                raise
            except Exception:
                outcome = None
            if outcome is not None:
                return outcome
            if attempt + 1 < attempts:
                await self._sleep_delay(self.backoff_s * (2**attempt))
        return ReportOutcome(status="retry", http_status=last_status)

    async def _drain_locked(self, attempts_per_interval: int) -> ReportOutcome:
        last_lease: HostedLease | None = None
        while self._pending:
            interval = self._pending[0]
            outcome = await self._send_interval(interval, attempts_per_interval)
            if outcome.status == "retry":
                return outcome
            self._pending.popleft()
            if outcome.status == "stop":
                return outcome
            if outcome.lease is not None:
                last_lease = outcome.lease
        return ReportOutcome(status="ack", lease=last_lease)

    async def report(self, interval: MeterInterval) -> ReportOutcome:
        """Queues `interval` and drains the pending queue in order.

        Returns the drain outcome (`ack`, `retry` or `stop`). When
        `pending_max` intervals are already retained, the interval is
        not queued and a `stop` outcome is returned instead of dropping
        any retained interval."""
        async with self._lock:
            if len(self._pending) >= self.pending_max:
                self.dropped += 1
                log.warning(
                    "hosted interval pending overflow lease_id=%s dropped=%s pending_count=%s",
                    interval.lease_id,
                    self.dropped,
                    len(self._pending),
                )
                return ReportOutcome(status="stop", reason=StopReason.STOPPED.value)
            self._pending.append(interval)
            return await self._drain_locked(attempts_per_interval=self.max_attempts)

    async def drain(self) -> ReportOutcome:
        """Retries every retained interval once, in order. Returns an
        `ack` outcome immediately when nothing is pending."""
        async with self._lock:
            if not self._pending:
                return ReportOutcome(status="ack")
            return await self._drain_locked(attempts_per_interval=1)

    async def renew(
        self,
        lease: HostedLease,
        *,
        expected_expires_at_ms: int | None = None,
        remaining_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> HostedLease | None:
        """Asks the service to renew `lease` beyond
        `expected_expires_at_ms` (falling back to the lease's own expiry).

        Raises `LeaseRejected` when no expected expiry is known, when
        the service answers with a stop status, or when an identical
        request already produced a stop. Returns the advanced lease
        (or the cached result of an identical request), or `None` when
        the service did not answer with an advancing lease within the
        attempt/budget limits (`remaining_s` caps the total budget
        when given)."""
        expected = expected_expires_at_ms
        if expected is None:
            expected = getattr(lease, "expires_at_unix_ms", None)
        if not _is_int(expected):
            log.warning(
                "hosted renew missing expected expiry lease_id=%s",
                getattr(lease, "lease_id", ""),
            )
            raise LeaseRejected(
                StopReason.STOPPED,
                "hosted renew requires expected_expires_at_ms from the claim or the latest accepted extension",
            )
        expected = int(expected)
        body = json.dumps(
            {
                "lease_id": lease.lease_id,
                "epoch": lease.epoch,
                "fence": lease.fence,
                "worker_id": lease.worker_id,
                "room": lease.room,
                "dispatch_job_id": lease.dispatch_job_id,
                "rate_revision": lease.rate_revision,
                "expected_expires_at_ms": expected,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        payload_hash = hashlib.sha256(body).hexdigest()
        idempotency_key = f"hosted-renew:{lease.lease_id}:{lease.epoch}:{lease.fence}:{expected}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }
        signature = self._signature_header(body)
        if signature is not None:
            headers["X-Lingospeak-Signature"] = signature
        url = f"{self.base_url}/v1/service/hosted/renew"
        cache_key = (idempotency_key, payload_hash)
        async with self._renew_lock:
            if self._renew_cache_key == cache_key:
                if self._renew_cached_reason is not None:
                    raise LeaseRejected(self._renew_cached_reason)
                return self._renew_cached_lease
            clock_fn = clock if clock is not None else time.monotonic
            budget_end: float | None = None
            attempts = 1
            if remaining_s is not None:
                try:
                    budget_end = float(clock_fn()) + max(0.0, float(remaining_s))
                    attempts = max(1, int(self.max_attempts))
                except (TypeError, ValueError):
                    budget_end = None
                    attempts = 1
            for attempt in range(attempts):
                timeout = self.timeout_s
                if budget_end is not None:
                    left_s = budget_end - float(clock_fn())
                    if left_s <= 0:
                        return None
                    timeout = min(timeout, left_s)
                status: int | None = None
                response_body: object = b""
                try:
                    status, response_body = await asyncio.wait_for(
                        self._call_transport("POST", url, headers, body, timeout=timeout),
                        timeout=timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    status = None
                    response_body = b""
                if status is not None and 200 <= status < 300:
                    data = _payload_fields(_parse_json_object(response_body) or {})
                    merged: dict = {
                        "lease_id": lease.lease_id,
                        "epoch": lease.epoch,
                        "fence": lease.fence,
                        "room": lease.room,
                        "session_id": lease.session_id,
                        "worker_id": lease.worker_id,
                        "dispatch_job_id": lease.dispatch_job_id,
                        "rate_revision": lease.rate_revision,
                        "expires_at_unix_ms": expected,
                    }
                    if lease.stop_after_ms is not None:
                        merged["stop_after_ms"] = lease.stop_after_ms
                    merged.update(data)
                    try:
                        renewed_lease = HostedLease.from_dict(merged)
                    except (ValueError, TypeError):
                        log.warning(
                            "hosted renew invalid lease lease_id=%s status=%s",
                            lease.lease_id,
                            status,
                        )
                    else:
                        bindings_match = all(
                            getattr(renewed_lease, field) == getattr(lease, field)
                            for field in (
                                "worker_id",
                                "room",
                                "dispatch_job_id",
                                "rate_revision",
                            )
                        )
                        advances = (
                            renewed_lease.lease_id == lease.lease_id
                            and renewed_lease.epoch == lease.epoch
                            and renewed_lease.fence >= lease.fence
                            and _is_int(renewed_lease.expires_at_unix_ms)
                            and int(renewed_lease.expires_at_unix_ms) > expected
                            and bindings_match
                        )
                        if advances:
                            self._renew_cache_key = cache_key
                            self._renew_cached_lease = renewed_lease
                            self._renew_cached_reason = None
                            return renewed_lease
                        log.warning(
                            "hosted renew non-advancing ack lease_id=%s status=%s",
                            lease.lease_id,
                            status,
                        )
                elif status == 409:
                    reason = _stop_reason_from_body(response_body)
                    self._renew_cache_key = cache_key
                    self._renew_cached_lease = None
                    self._renew_cached_reason = reason
                    raise LeaseRejected(reason)
                elif status == 402:
                    self._renew_cache_key = cache_key
                    self._renew_cached_lease = None
                    self._renew_cached_reason = StopReason.INSUFFICIENT
                    raise LeaseRejected(StopReason.INSUFFICIENT)
                elif status == 403:
                    self._renew_cache_key = cache_key
                    self._renew_cached_lease = None
                    self._renew_cached_reason = StopReason.FORBIDDEN
                    raise LeaseRejected(StopReason.FORBIDDEN)
                elif status == 401:
                    self._renew_cache_key = cache_key
                    self._renew_cached_lease = None
                    self._renew_cached_reason = StopReason.UNAUTHENTICATED
                    raise LeaseRejected(StopReason.UNAUTHENTICATED)
                elif status is not None and 400 <= status < 500 and status != 429:
                    self._renew_cache_key = cache_key
                    self._renew_cached_lease = None
                    self._renew_cached_reason = StopReason.STOPPED
                    raise LeaseRejected(StopReason.STOPPED)
                if attempt + 1 >= attempts:
                    break
                delay = self.backoff_s * (2**attempt)
                if budget_end is not None:
                    left_s = budget_end - float(clock_fn())
                    if left_s <= 0 or delay >= left_s:
                        break
                try:
                    await self._sleep_delay(delay)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    break
            return None


class IntervalAccumulator:
    """Accumulates frame durations into meter intervals."""

    def __init__(
        self,
        guard: LeaseGuard,
        *,
        frame_s: float = 0.04,
        report_interval_s: float = DEFAULT_REPORT_INTERVAL_S,
        caller_disconnect_grace_s: float = DEFAULT_CALLER_DISCONNECT_GRACE_S,
        caller_gone_end_s: float = DEFAULT_CALLER_GONE_END_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        emit: Callable[[MeterInterval], None],
        run_id: str = "",
        run_digest: str = "",
        scenario_digest: str = "",
        helper_digest: str = "",
        avatar_digest: str = "",
    ) -> None:
        """Accumulates `frame_s` seconds per recorded frame into pending
        counters, handing each flushed `MeterInterval` to `emit`.

        Speech counts only while the caller is connected, plus up to
        `caller_disconnect_grace_s` after the caller disconnects.
        `set_caller_connected` feeds that state; it starts connected,
        so callers that never report presence keep the legacy
        behavior. Raises `ValueError` for a negative grace or gone
        timeout."""
        if float(caller_disconnect_grace_s) < 0 or float(caller_gone_end_s) < 0:
            raise ValueError("caller disconnect grace and gone timeout must be non-negative")
        self.guard = guard
        self.frame_s = float(frame_s)
        self.report_interval_s = float(report_interval_s)
        self.caller_disconnect_grace_s = float(caller_disconnect_grace_s)
        self.caller_gone_end_s = float(caller_gone_end_s)
        self._caller_connected = True
        self._caller_disconnected_mono: float | None = None
        self.clock = clock
        self.wall = wall
        self.emit = emit
        self.run_id = str(run_id or "")
        self.run_digest = str(run_digest or "")
        self.scenario_digest = str(scenario_digest or "")
        self.helper_digest = str(helper_digest or "")
        self.avatar_digest = str(avatar_digest or "")
        self._served_s = 0.0
        self._speaking_s = 0.0
        self._total_served_s = 0.0
        self._total_speaking_s = 0.0
        self._seq = 0
        self._frame_seq = 0
        self._last_frame_monotonic_ms = 0
        try:
            self._started_mono = float(clock())
        except Exception:
            self._started_mono = 0.0
        self._reported_speaking_ms = 0

    @property
    def total_served_s(self) -> float:
        """Cumulative served seconds across all flushes."""
        return self._total_served_s

    @property
    def total_speaking_s(self) -> float:
        """Cumulative speaking seconds across all flushes."""
        return self._total_speaking_s

    @property
    def pending_served_s(self) -> float:
        """Served seconds not yet flushed into an interval."""
        return self._served_s

    @property
    def pending_speaking_s(self) -> float:
        """Speaking seconds not yet flushed into an interval."""
        return self._speaking_s

    @property
    def served_s(self) -> float:
        """Alias of `pending_served_s` (the same counter)."""
        return self._served_s

    @property
    def speaking_s(self) -> float:
        """Alias of `pending_speaking_s` (the same counter)."""
        return self._speaking_s

    def set_caller_connected(self, connected: bool) -> None:
        """Records caller presence. The first disconnect starts the
        grace and gone clocks; reconnecting clears both. A repeated
        disconnect while already disconnected changes nothing, so the
        absence stays measured from the original drop."""
        if connected:
            self._caller_connected = True
            self._caller_disconnected_mono = None
            return
        if self._caller_connected:
            self._caller_connected = False
            try:
                self._caller_disconnected_mono = float(self.clock())
            except Exception:
                self._caller_disconnected_mono = 0.0

    @property
    def caller_connected(self) -> bool:
        """Whether the caller is currently reported connected."""
        return self._caller_connected

    @property
    def caller_disconnected_s(self) -> float | None:
        """Seconds since the caller disconnected, or `None` while connected."""
        if self._caller_connected or self._caller_disconnected_mono is None:
            return None
        try:
            return max(0.0, float(self.clock()) - self._caller_disconnected_mono)
        except Exception:
            return 0.0

    def caller_speech_allowed(self) -> bool:
        """Whether this moment's speech counts: the caller is connected,
        or the disconnect is still within the grace window."""
        disconnected_for = self.caller_disconnected_s
        if disconnected_for is None:
            return True
        return disconnected_for < self.caller_disconnect_grace_s

    def caller_gone_timed_out(self) -> bool:
        """Whether the caller has been continuously disconnected for at
        least `caller_gone_end_s`."""
        disconnected_for = self.caller_disconnected_s
        return disconnected_for is not None and disconnected_for >= self.caller_gone_end_s

    def record_frame(self, *, speech: bool, idle: bool) -> bool:
        """Records one frame; returns `False` (recording nothing) when
        the guard rejects it.

        Adds `frame_s` to served time always (served measures the
        worker's own frame production, which does not stop at a caller
        drop), and to speaking time only for a speech frame that is not
        idle while speech counts (see `caller_speech_allowed`).
        Speaking is the priced quantity, so freezing it is what stops
        charging unheard speech; served keeps flowing so intervals
        keep flushing on cadence through a drop and a reconnect
        continues the same lease. Flushes a non-final interval when
        pending served time reaches `report_interval_s`."""
        if not self.guard.check():
            return False
        self._served_s += self.frame_s
        self._total_served_s += self.frame_s
        if speech and not idle and self.caller_speech_allowed():
            self._speaking_s += self.frame_s
            self._total_speaking_s += self.frame_s
        self._frame_seq += 1
        self._last_frame_monotonic_ms = int(self.clock() * 1000)
        if self._served_s >= self.report_interval_s:
            self.flush(final=False)
        return True

    def flush(self, *, final: bool = False) -> MeterInterval | None:
        """Emits and returns the pending interval, or `None` when
        nothing is pending or no lease is set. Emitting clears the
        pending counters; `final` marks the interval final."""
        if self._served_s <= 0:
            return None
        lease = self.guard.lease
        if lease is None:
            return None
        self._seq += 1
        served_ms = int(round(self._served_s * 1000))
        speaking_ms = min(int(round(self._speaking_s * 1000)), served_ms)
        try:
            elapsed_ms = max(0, int(round((float(self.clock()) - self._started_mono) * 1000)))
            allowance_ms = elapsed_ms + 2000 - self._reported_speaking_ms
            speaking_ms = min(speaking_ms, max(0, allowance_ms))
        except Exception:
            pass
        interval = MeterInterval(
            lease_id=lease.lease_id,
            epoch=lease.epoch,
            fence=lease.fence,
            seq=self._seq,
            served_ms=served_ms,
            speaking_ms=speaking_ms,
            worker_id=lease.worker_id,
            room=lease.room,
            dispatch_job_id=lease.dispatch_job_id,
            rate_revision=lease.rate_revision,
            occurred_at_ms=int(self.wall() * 1000),
            monotonic_ms=int(self.clock() * 1000),
            final=bool(final),
            envelope_version=(
                METER_ENVELOPE_V2
                if (
                    self.run_id
                    or self.run_digest
                    or self.scenario_digest
                    or self.helper_digest
                    or self.avatar_digest
                )
                else 1
            ),
            run_id=self.run_id,
            run_digest=self.run_digest,
            scenario_digest=self.scenario_digest,
            helper_digest=self.helper_digest,
            avatar_digest=self.avatar_digest,
            frame_seq=self._frame_seq,
            frame_monotonic_ms=self._last_frame_monotonic_ms,
        )
        self._served_s = 0.0
        self._speaking_s = 0.0
        self._last_frame_monotonic_ms = 0
        self._reported_speaking_ms += speaking_ms
        self.emit(interval)
        return interval


class MeteringSession:
    """Owns the accumulator, reporter task, and renewal watchdog."""

    def __init__(
        self,
        guard: LeaseGuard,
        reporter: IntervalReporter,
        *,
        report_interval_s: float = DEFAULT_REPORT_INTERVAL_S,
        frame_s: float = 0.04,
        clock: Callable[[], float] | None = None,
        wall: Callable[[], float] | None = None,
        poll_s: float = 0.05,
        renew_before_s: float = 3.0,
        drain_timeout_s: float = 5.0,
        caller_disconnect_grace_s: float = DEFAULT_CALLER_DISCONNECT_GRACE_S,
        caller_gone_end_s: float = DEFAULT_CALLER_GONE_END_S,
        on_stop: Callable[[StopReason], None] | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
        retry_jitter: Callable[[], float] | None = None,
        queue_max: int = 240,
        run_id: str = "",
        run_digest: str = "",
        scenario_digest: str = "",
        helper_digest: str = "",
        avatar_digest: str = "",
    ) -> None:
        """Owns an `IntervalAccumulator` feeding `reporter` through a
        bounded queue (`queue_max` intervals).

        `clock`/`wall` default to the guard's. `retry_sleep` defaults to
        `asyncio.sleep` and pauses between a failed interval report and
        its drain retry; `retry_jitter` defaults to a uniform draw from
        0.75 to 1.25 scaling the retry backoff. `on_stop(reason)`, when
        given, runs after the guard's own stop callback; stop callback
        exceptions are logged, not raised. Raises `ValueError` when
        `queue_max` is below 1."""
        if int(queue_max) < 1:
            raise ValueError("hosted metering queue_max must be at least 1")
        self._queue_max = int(queue_max)
        self.guard = guard
        self.reporter = reporter
        self._guard = guard
        self._reporter = reporter
        self._poll_s = float(poll_s)
        self._renew_before_s = float(renew_before_s)
        self._drain_timeout_s = float(drain_timeout_s)
        self._caller_disconnect_grace_s = float(caller_disconnect_grace_s)
        self._caller_gone_end_s = float(caller_gone_end_s)
        self._user_on_stop = on_stop
        resolved_clock = clock if clock is not None else getattr(guard, "clock", time.monotonic)
        resolved_wall = wall if wall is not None else getattr(guard, "wall", time.time)
        self._clock = resolved_clock
        self._retry_sleep = retry_sleep if retry_sleep is not None else asyncio.sleep
        self._retry_jitter = (
            retry_jitter if retry_jitter is not None else (lambda: random.uniform(0.75, 1.25))
        )
        self._consecutive_report_failures = 0
        self._last_failure_log_mono: float | None = None
        self._suppressed_failure_logs = 0
        self._queue: asyncio.Queue | None = None
        self._reporter_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._started = False
        self._closed = False
        self._stop_requested = False
        self._stop_event: asyncio.Event | None = None
        self._chained_on_stop = None
        self._intervals_emitted = 0
        self._intervals_acked = 0
        self._intervals_dropped = 0
        self.accumulator = IntervalAccumulator(
            guard,
            frame_s=frame_s,
            report_interval_s=report_interval_s,
            caller_disconnect_grace_s=caller_disconnect_grace_s,
            caller_gone_end_s=caller_gone_end_s,
            clock=resolved_clock,
            wall=resolved_wall,
            emit=self._enqueue,
            run_id=run_id,
            run_digest=run_digest,
            scenario_digest=scenario_digest,
            helper_digest=helper_digest,
            avatar_digest=avatar_digest,
        )
        self._accumulator = self.accumulator

    @property
    def enabled(self) -> bool:
        """Whether metering is on (the guard's `enabled`)."""
        return bool(self.guard.enabled)

    @property
    def stats(self) -> dict[str, int]:
        """Counters: intervals emitted, acked and dropped, plus
        `reporter_dropped` when the reporter exposes a dropped count."""
        stats = {
            "intervals_emitted": self._intervals_emitted,
            "intervals_acked": self._intervals_acked,
            "intervals_dropped": self._intervals_dropped,
        }
        reporter_dropped = _reporter_dropped(self.reporter)
        if reporter_dropped is not None:
            stats["reporter_dropped"] = reporter_dropped
        return stats

    @property
    def pending_count(self) -> int:
        """Intervals queued here plus intervals retained by the reporter."""
        queued = self._queue.qsize() if self._queue is not None else 0
        return queued + _pending_count_of(self.reporter)

    def _enqueue(self, interval: MeterInterval) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._queue_max)
        self._intervals_emitted += 1
        try:
            self._queue.put_nowait(interval)
        except asyncio.QueueFull:
            self._intervals_dropped += 1
            log.warning(
                "hosted metering queue overflow lease_id=%s dropped=%s queue_max=%s",
                interval.lease_id,
                self._intervals_dropped,
                self._queue_max,
            )
            self.guard.stop(StopReason.STOPPED)

    def record_frame(self, *, speech: bool, idle: bool) -> bool:
        """Records one frame via the accumulator. When metering is
        disabled this records nothing and returns `True`."""
        if not self.enabled:
            return True
        return self.accumulator.record_frame(speech=speech, idle=idle)

    def set_caller_connected(self, connected: bool) -> None:
        """Feeds caller presence to the accumulator (see
        `IntervalAccumulator.set_caller_connected`). The watchdog
        stops the guard with `CALLER_DISCONNECTED_TIMEOUT` once the
        caller has been continuously gone for `caller_gone_end_s`;
        a reconnect before that clears the timer and counting
        resumes on the same lease and interval sequence."""
        self.accumulator.set_caller_connected(connected)

    def flush(self, *, final: bool = False) -> MeterInterval | None:
        """Flushes the accumulator; `None` when metering is disabled
        or nothing is pending."""
        if not self.enabled:
            return None
        return self.accumulator.flush(final=final)

    def _install_chained_on_stop(self) -> None:
        prior = self.guard.on_stop
        user = self._user_on_stop

        def chained(reason: StopReason) -> None:
            if prior is not None:
                try:
                    prior(reason)
                except Exception:
                    log.warning("hosted lease stop callback failed reason=%s", reason.value)
            self._stop_requested = True
            if self._stop_event is not None:
                self._stop_event.set()
            if user is not None and user is not prior:
                try:
                    user(reason)
                except Exception:
                    log.warning("hosted lease stop callback failed reason=%s", reason.value)

        self._chained_on_stop = chained
        self.guard.on_stop = chained

    async def start(self) -> None:
        """Starts the reporter and renewal watchdog tasks. A no-op when
        disabled or already started."""
        if self._started or not self.enabled:
            return
        self._started = True
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._queue_max)
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        self._install_chained_on_stop()
        self._reporter_task = asyncio.create_task(self._reporter_loop())
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    def _clear_queue(self) -> None:
        if self._queue is None:
            return
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()

    def _handle_stop(self, reason: StopReason) -> None:
        self.guard.stop(reason)
        queued = self._queue.qsize() if self._queue is not None else 0
        self._intervals_dropped += queued + 1
        self._clear_queue()

    def _reset_report_failures(self) -> None:
        self._consecutive_report_failures = 0
        self._last_failure_log_mono = None
        self._suppressed_failure_logs = 0

    def _log_report_failure(self, interval: MeterInterval, http_status: object) -> None:
        try:
            now_mono = float(self._clock())
        except Exception:
            now_mono = time.monotonic()
        if (
            self._last_failure_log_mono is not None
            and now_mono - self._last_failure_log_mono < REPORT_FAILURE_LOG_INTERVAL_S
        ):
            self._suppressed_failure_logs += 1
            return
        suppressed = self._suppressed_failure_logs
        self._suppressed_failure_logs = 0
        self._last_failure_log_mono = now_mono
        log.warning(
            "hosted interval report failed lease_id=%s seq=%s http_status=%s attempt=%s suppressed=%s",
            interval.lease_id,
            interval.seq,
            http_status if http_status is not None else "none",
            self._consecutive_report_failures,
            suppressed,
        )

    async def _reporter_loop(self) -> None:
        queue = self._queue
        assert queue is not None
        while True:
            interval = await queue.get()
            try:
                failure_status: object = None
                try:
                    outcome = await _maybe_await(self.reporter.report(interval))
                except LeaseRejected as exc:
                    outcome = ReportOutcome(status="stop", reason=exc.reason.value)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failure_status = type(exc).__name__
                    outcome = ReportOutcome(status="retry")
                if outcome is None:
                    self._intervals_acked += 1
                    self._reset_report_failures()
                    continue
                status = getattr(outcome, "status", "")
                if status == "ack":
                    self._intervals_acked += 1
                    self._reset_report_failures()
                    lease = getattr(outcome, "lease", None)
                    if lease is not None:
                        self.guard.accept_renewal(lease)
                elif status == "stop":
                    self._handle_stop(_to_stop_reason(getattr(outcome, "reason", "")))
                    break
                else:
                    if failure_status is None:
                        failure_status = getattr(outcome, "http_status", None)
                    failure_index = self._consecutive_report_failures
                    self._consecutive_report_failures += 1
                    self._log_report_failure(interval, failure_status)
                    await self._maybe_retry_sleep(
                        retry_backoff_delay_s(failure_index, self._retry_jitter())
                    )
                    drain = getattr(self.reporter, "drain", None)
                    if callable(drain):
                        try:
                            drain_outcome = await _maybe_await(drain())
                        except LeaseRejected as exc:
                            drain_outcome = ReportOutcome(status="stop", reason=exc.reason.value)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.warning(
                                "hosted interval drain failed lease_id=%s seq=%s",
                                interval.lease_id,
                                interval.seq,
                            )
                            drain_outcome = None
                        if (
                            drain_outcome is not None
                            and getattr(drain_outcome, "status", None) == "stop"
                        ):
                            self._handle_stop(_to_stop_reason(getattr(drain_outcome, "reason", "")))
                            break
                        if (
                            drain_outcome is not None
                            and getattr(drain_outcome, "status", None) == "ack"
                        ):
                            self._reset_report_failures()
            finally:
                queue.task_done()

    async def _maybe_retry_sleep(self, delay: float) -> None:
        await _maybe_await(self._retry_sleep(delay))

    async def _call_renew(self, lease: HostedLease):
        renew = getattr(self.reporter, "renew", None)
        if not callable(renew):
            return None
        kwargs: dict = {}
        try:
            parameters = inspect.signature(renew).parameters
        except (TypeError, ValueError):
            parameters = {}
        has_var_keyword = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )

        def wants(name: str) -> bool:
            return has_var_keyword or name in parameters

        if wants("expected_expires_at_ms"):
            kwargs["expected_expires_at_ms"] = self.guard.expected_expires_at_ms
        if wants("remaining_s"):
            kwargs["remaining_s"] = self.guard.remaining_s()
        if wants("clock"):
            kwargs["clock"] = getattr(self.guard, "clock", time.monotonic)
        return await _maybe_await(renew(lease, **kwargs))

    async def _watchdog_loop(self) -> None:
        last_attempt_mono: float | None = None
        while self.guard.stop_reason is None:
            if self.accumulator.caller_gone_timed_out():
                self.guard.stop(StopReason.CALLER_DISCONNECTED_TIMEOUT)
                break
            if self.guard.enabled and self.guard.lease is not None:
                remaining = self.guard.remaining_s()
                if remaining is not None and remaining <= self._renew_before_s:
                    guard_clock = getattr(self.guard, "clock", time.monotonic)
                    now_mono = float(guard_clock())
                    if last_attempt_mono is None or now_mono - last_attempt_mono >= 1.0:
                        last_attempt_mono = now_mono
                        renew = getattr(self.reporter, "renew", None)
                        if callable(renew):
                            try:
                                new_lease = await self._call_renew(self.guard.lease)
                            except LeaseRejected as exc:
                                self.guard.stop(exc.reason)
                                break
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                log.warning(
                                    "hosted lease renew failed lease_id=%s",
                                    self.guard.lease.lease_id
                                    if self.guard.lease is not None
                                    else "",
                                )
                                new_lease = None
                            if new_lease is not None:
                                if not self.guard.accept_renewal(cast(HostedLease, new_lease)):
                                    log.warning(
                                        "hosted lease renew ack rejected lease_id=%s expected_expires_at_ms=%s",
                                        self.guard.lease.lease_id
                                        if self.guard.lease is not None
                                        else "",
                                        self.guard.expected_expires_at_ms,
                                    )
                                    if not self.guard.check():
                                        break
            if not self.guard.check():
                break
            await asyncio.sleep(self._poll_s)

    async def aclose(self, *, final: bool = True) -> None:
        """When enabled, flushes the final interval (unless
        `final=False`), drains the reporter within the drain timeout,
        and stops both tasks. Safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        if not self.enabled:
            return
        if final:
            self.flush(final=True)
        wait_deadline = time.monotonic() + self._drain_timeout_s
        outcome_label = "timeout"
        while time.monotonic() < wait_deadline:
            queue_empty = self._queue is None or self._queue.empty()
            if queue_empty and _pending_count_of(self.reporter) == 0:
                break
            drain = getattr(self.reporter, "drain", None)
            if callable(drain):
                try:
                    drain_outcome = await _maybe_await(drain())
                except LeaseRejected as exc:
                    self.guard.stop(exc.reason)
                    drain_outcome = None
                    outcome_label = f"stop:{exc.reason.value}"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("hosted interval drain failed")
                    drain_outcome = None
                    outcome_label = "error"
                if drain_outcome is not None:
                    status_label = str(getattr(drain_outcome, "status", "") or "outcome")
                    reason_label = getattr(drain_outcome, "reason", "")
                    outcome_label = (
                        f"{status_label}:{reason_label}" if reason_label else status_label
                    )
                if drain_outcome is not None and getattr(drain_outcome, "status", None) == "stop":
                    self.guard.stop(_to_stop_reason(getattr(drain_outcome, "reason", "")))
            await asyncio.sleep(0.05)
        abandoned = self.pending_count
        if abandoned > 0:
            lease_id = self.guard.lease.lease_id if self.guard.lease is not None else ""
            self._intervals_dropped += abandoned
            log.warning(
                "hosted metering drain timed out and abandoned pending lease_id=%s pending_count=%s outcome=%s",
                lease_id,
                abandoned,
                outcome_label,
            )
        tasks = [task for task in (self._reporter_task, self._watchdog_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
