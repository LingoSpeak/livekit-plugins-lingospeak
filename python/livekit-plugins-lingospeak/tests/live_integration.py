"""Live integration proof for livekit-plugins-lingospeak against a real SFU.

Manual script, not a unit test. For each scenario it mints its own room tokens
in-process from credentials you supply in environment names
(`LSW_DEV_LIVEKIT_AGENT_API_KEY`, `LSW_DEV_LIVEKIT_AGENT_API_SECRET` for join
tokens, `LSW_DEV_LIVEKIT_API_KEY` and `LSW_DEV_LIVEKIT_API_SECRET` for the
room-delete API; values are never printed), joins
three roles per room (test agent streaming TTS segments with
`DataStreamAudioOutput`, the plugin worker, and an independent subscriber), and
reports what the subscriber actually received over a measured window. Rooms are
deleted through the LiveKit API afterwards, pass or fail.

Run it against an isolated dev or local SFU only (never a production
host), with your credentials present in the environment names above, e.g. local:

    LSW_DEV_LIVEKIT_AGENT_API_KEY=... LSW_DEV_LIVEKIT_AGENT_API_SECRET=... \
    LSW_DEV_LIVEKIT_API_KEY=... LSW_DEV_LIVEKIT_API_SECRET=... \
      .venv/bin/python tests/live_integration.py --env-mode local --url ws://127.0.0.1:7880

Select the environment explicitly with `--env-mode` (`local`|`dev`) or
`LINGOSPEAK_ENV_MODE`; there is no default mode and no production mode.
Local mode accepts loopback hosts only. Dev mode accepts only the
allowlisted dev SFU host in `APPROVED_DEV_SFU_HOSTS` (exact match;
approval lives in code, never in a flag or env var). Credentials are read
only under dev-scoped env names in both modes; any prod-scoped
`LSW_LIVEKIT_*` name present is refused as mixed credentials, and a
mode/target mismatch (dev mode with a loopback URL, local mode with a
dev URL) is refused — all before credential use, network I/O, or child
launch. Credential genuineness cannot be proven offline: binding is by
env-name provenance, and the SFU
auth handshake is the only proof a value is real. The URL is required
(see `--url` / `LIVEKIT_URL`); there is no baked-in default.

Redirects: this script follows no redirects itself and derives the
room-delete API URL from the validated host only.
`_validate_redirect_location` pins any redirect Location a caller does
surface to the same allowlist. Limit: the LiveKit SDK owns the
signalling/API transports and exposes no redirect hook or
connected-host readback to this script, so a server-side redirect of an
approved URL cannot be detected here; approved hosts must not redirect
off-allowlist (server configuration, gated on C2).

with `LINGOSPEAK_AVATAR_PACKAGE` and `LINGOSPEAK_HELPER_BIN` set to the Maria
package and the built helper binary. Exit status is nonzero on any failed check.

With `--jsonl PATH`, each scenario result is also written as one JSON line
carrying the v2 envelope fields: run and scenario digests, helper and avatar
package digests, and the subscriber's last video frame sequence number and
monotonic timestamp. `--run-id` overrides the derived run id.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import sys
import time
from array import array
from urllib.parse import urlparse

from livekit import rtc
from livekit.agents.voice.avatar import DataStreamAudioOutput
from livekit.api import AccessToken, DeleteRoomRequest, LiveKitAPI, VideoGrants

from livekit.plugins.lingospeak import AvatarWorker, LingospeakAvatarConfig
from livekit.plugins.lingospeak._resample import float_to_int16_bytes
from livekit.plugins.lingospeak.metering import path_digest

AVATAR_IDENTITY = "lingospeak-avatar"
AGENT_IDENTITY = "lingospeak-test-agent"
SEGMENT_RATE = 24000


def mint(
    api_key: str, api_secret: str, identity: str, room: str, *, publish: bool, agent: bool = False
) -> str:
    """Mints one room token in-process. The secret signs only; it is never printed."""
    grants = VideoGrants(
        room_join=True,
        room=room,
        can_publish=publish,
        can_subscribe=True,
        can_publish_data=True,
        agent=agent,
    )
    return (
        AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(grants)
        .to_jwt()
    )


def speech_segment(seconds: float) -> array:
    """A loud syllabic tone at the segment rate: speech-like level for the engine gate."""
    total = int(SEGMENT_RATE * seconds)
    out = array("f")
    for i in range(total):
        t = i / SEGMENT_RATE
        gate = 1.0 if (int(t * 5) % 2 == 0) else 0.15
        out.append(
            gate * (0.30 * math.sin(2 * math.pi * 300 * t) + 0.15 * math.sin(2 * math.pi * 900 * t))
        )
    return out


class Subscriber:
    """Counts what an independent room participant actually receives."""

    def __init__(self, room: rtc.Room) -> None:
        self.video_frames = 0
        self.audio_frames = 0
        self.audio_samples = 0
        self.video_codec: str | None = None
        self.first_video_at: float | None = None
        self.last_video_frame_monotonic_ms = 0
        self.first_audio_at: float | None = None
        self.audio_frame_info: list[dict] = []
        self.tracks: list[dict] = []
        self.segment_started_at: float | None = None
        self.first_speech_at: float | None = None
        self.loud_audio_samples = 0
        self.tasks: list[asyncio.Task] = []
        room.on("track_subscribed", self._on_track_subscribed)

    def _on_track_subscribed(self, track, publication, participant) -> None:
        self.tracks.append(
            {
                "participant": participant.identity,
                "kind": track.kind.name if hasattr(track.kind, "name") else str(track.kind),
                "mime_type": getattr(publication, "mime_type", "") or "",
            }
        )
        if track.kind == rtc.TrackKind.KIND_VIDEO:
            kind = getattr(publication, "mime_type", "") or ""
            self.video_codec = kind
            self.tasks.append(asyncio.create_task(self._count_video(rtc.VideoStream(track))))
        elif track.kind == rtc.TrackKind.KIND_AUDIO:
            self.tasks.append(asyncio.create_task(self._count_audio(rtc.AudioStream(track))))

    async def _count_video(self, stream) -> None:
        async for _frame in stream:
            self.video_frames += 1
            now = time.monotonic()
            self.last_video_frame_monotonic_ms = int(now * 1000)
            if self.first_video_at is None:
                self.first_video_at = now

    async def _count_audio(self, stream) -> None:
        async for event in stream:
            frame = getattr(event, "frame", event)
            self.audio_frames += 1
            self.audio_samples += frame.samples_per_channel
            if len(self.audio_frame_info) < 5:
                self.audio_frame_info.append(
                    {
                        "samples_per_channel": frame.samples_per_channel,
                        "sample_rate": frame.sample_rate,
                        "num_channels": frame.num_channels,
                    }
                )
            if self.first_audio_at is None:
                self.first_audio_at = time.monotonic()
            data = bytes(frame.data)
            if data:
                values = array("h")
                values.frombytes(data[: len(data) - len(data) % 2])
                if values and max(abs(int(v)) for v in values) > 1000:
                    self.loud_audio_samples += frame.samples_per_channel
                    now = time.monotonic()
                    if (
                        self.first_speech_at is None
                        and self.segment_started_at is not None
                        and now >= self.segment_started_at
                    ):
                        self.first_speech_at = now

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


async def delete_room(https_url: str, api_key: str, api_secret: str, room: str) -> None:
    api = LiveKitAPI(https_url, api_key, api_secret)
    try:
        await api.room.delete_room(DeleteRoomRequest(room=room))
    finally:
        await api.aclose()


async def run_scenario(
    label: str,
    room: str,
    *,
    url: str,
    https_url: str,
    agent_key: str,
    agent_secret: str,
    api_key: str,
    api_secret: str,
    package: str,
    measure_seconds: float,
    segment_seconds: float,
) -> dict:
    agent_room = rtc.Room()
    subscriber_room = rtc.Room()
    worker: AvatarWorker | None = None
    subscriber: Subscriber | None = None
    result: dict = {"label": label, "room": room}
    try:
        await agent_room.connect(
            url, mint(agent_key, agent_secret, AGENT_IDENTITY, room, publish=True, agent=True)
        )
        config = LingospeakAvatarConfig(
            avatar_package=package,
            identity=AVATAR_IDENTITY,
            sender_identity=AGENT_IDENTITY,
        )
        worker = AvatarWorker(config)
        await worker.start(
            url=url, token=mint(agent_key, agent_secret, AVATAR_IDENTITY, room, publish=True)
        )

        subscriber = Subscriber(subscriber_room)
        await subscriber_room.connect(
            url,
            mint(agent_key, agent_secret, f"{label}-subscriber", room, publish=False),
        )
        deadline = time.monotonic() + 20
        while subscriber.video_codec is None and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if subscriber.video_codec is None:
            raise RuntimeError("subscriber never received the avatar video track")

        output = DataStreamAudioOutput(
            agent_room,
            destination_identity=AVATAR_IDENTITY,
            sample_rate=SEGMENT_RATE,
        )
        segment = speech_segment(segment_seconds)
        per_chunk = SEGMENT_RATE // 10
        started = time.monotonic()
        subscriber.segment_started_at = started
        for offset in range(0, len(segment), per_chunk):
            piece = segment[offset : offset + per_chunk]
            await output.capture_frame(
                rtc.AudioFrame(float_to_int16_bytes(piece), SEGMENT_RATE, 1, len(piece))
            )
        output.flush()
        await asyncio.sleep(max(0.0, started + measure_seconds - time.monotonic()))

        result.update(
            {
                "video_frames": subscriber.video_frames,
                "video_frame_seq": subscriber.video_frames,
                "last_video_frame_monotonic_ms": subscriber.last_video_frame_monotonic_ms,
                "video_fps": round(subscriber.video_frames / measure_seconds, 2),
                "video_codec": subscriber.video_codec,
                "audio_frames": subscriber.audio_frames,
                "audio_seconds": round(subscriber.audio_samples / 48000, 2),
                "loud_audio_seconds": round(subscriber.loud_audio_samples / 48000, 2),
                "first_video_latency_s": None
                if subscriber.first_video_at is None
                else round(subscriber.first_video_at - started, 3),
                "first_speech_audio_latency_s": None
                if subscriber.first_speech_at is None
                else round(subscriber.first_speech_at - started, 3),
                "generator_stats": dict(worker._generator.stats) if worker._generator else {},
                "measure_seconds": measure_seconds,
                "segment_seconds": segment_seconds,
                "subscriber_tracks": subscriber.tracks,
                "subscriber_audio_frames": subscriber.audio_frame_info,
                "failed_checks": [],
            }
        )
        if subscriber.video_frames < int(measure_seconds * 10):
            result["failed_checks"].append(
                f"too few video frames received: {subscriber.video_frames}"
            )
        if subscriber.loud_audio_samples < int(48000 * segment_seconds * 0.5):
            result["failed_checks"].append(
                f"too little loud speech audio received: {subscriber.loud_audio_samples} samples"
            )
    except BaseException as e:
        result["error"] = f"{type(e).__name__}: {e}"
    finally:
        if subscriber is not None:
            await subscriber.close()
        if worker is not None:
            await worker.aclose()
        if subscriber_room.isconnected():
            await subscriber_room.disconnect()
        if agent_room.isconnected():
            await agent_room.disconnect()
        try:
            await delete_room(https_url, api_key, api_secret, room)
            result["room_deleted"] = True
        except Exception as e:
            result["delete_error"] = f"{type(e).__name__}: {e}: {e}"
    return result


def _result_failed(result: dict) -> bool:
    return bool(result.get("error") or result.get("failed_checks") or result.get("delete_error"))


def _canonical_digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _scenario_digest(label: str, *, measure_seconds: float, segment_seconds: float) -> str:
    return _canonical_digest(
        {
            "label": label,
            "measure_seconds": measure_seconds,
            "segment_seconds": segment_seconds,
        }
    )


def _run_digest(*, env_mode: str, host: str, avatar_digest: str, helper_digest: str, labels) -> str:
    return _canonical_digest(
        {
            "env_mode": env_mode,
            "host": host,
            "avatar_digest": avatar_digest,
            "helper_digest": helper_digest,
            "scenarios": list(labels),
        }
    )


_SECRET_RESULT_KEYS = frozenset(
    {"agent_key", "agent_secret", "api_key", "api_secret", "token", "access_token"}
)


def build_jsonl_records(
    results: list[dict],
    *,
    run_id: str,
    run_digest: str,
    helper_digest: str,
    avatar_digest: str,
    emitted_at_ms: int,
) -> list[dict]:
    """Builds one v2 envelope record per scenario result (no credential fields)."""
    records = []
    for result in results:
        label = str(result.get("label", ""))
        records.append(
            {
                "envelope_version": 2,
                "kind": "live_integration_scenario",
                "run_id": run_id,
                "run_digest": run_digest,
                "scenario_digest": _scenario_digest(
                    label,
                    measure_seconds=float(result.get("measure_seconds") or 0),
                    segment_seconds=float(result.get("segment_seconds") or 0),
                ),
                "helper_digest": helper_digest,
                "avatar_digest": avatar_digest,
                "emitted_at_ms": int(emitted_at_ms),
                "label": label,
                "room": str(result.get("room", "")),
                "frame_seq": int(result.get("video_frame_seq") or result.get("video_frames") or 0),
                "frame_monotonic_ms": int(result.get("last_video_frame_monotonic_ms") or 0),
                "failed": _result_failed(result),
                "result": {
                    key: value for key, value in result.items() if key not in _SECRET_RESULT_KEYS
                },
            }
        )
    return records


def write_jsonl_records(path, records: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
PROD_HOSTS = frozenset(
    {
        "lingospeak.ai",
        "www.lingospeak.ai",
        "api.lingospeak.ai",
        "rtc.lingospeak.ai",
        "turn.lingospeak.ai",
    }
)
# The only approved isolated dev SFU host (exact match; approval lives in
# code, never in a flag or env var). No substring/label heuristic: a host
# that merely contains "dev" somewhere in its name is refused.
APPROVED_DEV_SFU_HOSTS = frozenset({"rtc-dev.lingospeak.ai"})
ENV_MODES = ("local", "dev")
MODE_ENV_VAR = "LINGOSPEAK_ENV_MODE"

# Dev-scoped credential env names, read in BOTH modes (a local stack runs
# with the dev-scoped pair). Prod-scoped counterparts are never accepted:
# their presence is a mixed-credential refusal, not a fallback.
_CREDENTIAL_ENVS = {
    "agent_key": ("LSW_DEV_LIVEKIT_AGENT_API_KEY", "LSW_LIVEKIT_AGENT_API_KEY"),
    "agent_secret": ("LSW_DEV_LIVEKIT_AGENT_API_SECRET", "LSW_LIVEKIT_AGENT_API_SECRET"),
    "api_key": ("LSW_DEV_LIVEKIT_API_KEY", "LSW_LIVEKIT_API_KEY"),
    "api_secret": ("LSW_DEV_LIVEKIT_API_SECRET", "LSW_LIVEKIT_API_SECRET"),
}
_CREDENTIAL_PAIRS = (("agent_key", "agent_secret"), ("api_key", "api_secret"))


def _has_forbidden_url_chars(url: str) -> bool:
    return "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url)


def _parse_target_url(url: str) -> tuple[str, str, int | None] | None:
    """(scheme, normalized host, port) for a bare ws(s)://host[:port] URL, else None.

    Pure: no DNS, no network. Rejects userinfo, query/fragment, non-root
    paths, backslash/whitespace/control characters, non-canonical hosts,
    and out-of-range ports, so the string checked here is the string the
    client connects to (no parser differential left to exploit).
    """
    if not url or _has_forbidden_url_chars(url):
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    if parsed.path not in ("", "/"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    host = parsed.hostname.lower()
    if host.endswith("."):
        host = host[:-1]
    if (
        not host
        or host.endswith(".")
        or host.startswith(".")
        or ".." in host
        or "%" in host
        or "_" in host
    ):
        return None
    return parsed.scheme, host, port


def _is_isolated_url(url: str, env_mode: str | None = None) -> bool:
    """True only for an approved loopback URL (local mode) or the
    allowlisted dev SFU URL (dev mode, wss only). With env_mode=None,
    either approved class passes. Production, substring-dev, and
    malformed URLs never pass, in any mode."""
    parsed = _parse_target_url(url)
    if parsed is None:
        return False
    scheme, host, _port = parsed
    if host in PROD_HOSTS:
        return False
    if host in LOOPBACK_HOSTS:
        return env_mode in (None, "local")
    if host in APPROVED_DEV_SFU_HOSTS:
        return scheme == "wss" and env_mode in (None, "dev")
    return False


def _select_env_mode(value: str | None, environ=None) -> str | None:
    env = os.environ if environ is None else environ
    selected = value or env.get(MODE_ENV_VAR) or None
    return selected if selected in ENV_MODES else None


def _validate_redirect_location(location: str, env_mode: str) -> bool:
    """True when a redirect Location stays inside the approved target set.

    Empty and relative Locations are same-host by construction. Absolute
    and protocol-relative Locations must pass the same gate as the
    original --url for this mode (see the module docstring for the limit:
    SDK-internal redirects surface no Location to this script)."""
    if not location:
        return True
    if _has_forbidden_url_chars(location):
        return False
    parsed = urlparse(location)
    if not parsed.scheme and not parsed.netloc:
        return True
    return _is_isolated_url(location, env_mode)


def _derived_https_url(url: str) -> str:
    """Room-delete API URL rebuilt from the validated host only."""
    parsed = _parse_target_url(url)
    if parsed is None:  # unreachable after the main_async gate
        raise ValueError("unvalidated SFU URL")
    scheme, host, port = parsed
    shown = f"[{host}]" if ":" in host else host
    authority = f"{shown}:{port}" if port else shown
    return f"{'https' if scheme == 'wss' else 'http'}://{authority}"


def _read_bound_credentials(
    env_mode: str, environ=None
) -> tuple[dict[str, str] | None, str | None]:
    """(credentials, None) or (None, refusal detail naming env vars only).

    Binding rules, all decided before any credential is used: dev-scoped
    names required in both modes; any prod-scoped counterpart present is
    a mixed-credential refusal; values must be non-empty, whitespace/
    control-free, and each key must differ from its secret. Values are
    never included in the detail.
    """
    env = os.environ if environ is None else environ
    prod_present = [prod for _dev, prod in _CREDENTIAL_ENVS.values() if env.get(prod)]
    if prod_present:
        return None, (
            "refusing prod-scoped credential env names as mixed credentials "
            f"in {env_mode} mode: {', '.join(prod_present)} (supply dev-scoped names only)"
        )
    missing = [dev for dev, _prod in _CREDENTIAL_ENVS.values() if not env.get(dev)]
    if missing:
        return (
            None,
            f"missing required credential env names for {env_mode} mode: {', '.join(missing)}",
        )
    values = {role: env[dev] for role, (dev, _prod) in _CREDENTIAL_ENVS.items()}
    for role, value in values.items():
        if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
            return (
                None,
                f"refusing credential from {_CREDENTIAL_ENVS[role][0]}: whitespace or control characters",
            )
    for key_role, secret_role in _CREDENTIAL_PAIRS:
        if values[key_role] == values[secret_role]:
            return None, (
                f"refusing {_CREDENTIAL_ENVS[key_role][0]}/{_CREDENTIAL_ENVS[secret_role][0]}: key equals its secret"
            )
    return values, None


async def main_async(args) -> int:
    env_mode = _select_env_mode(getattr(args, "env_mode", None))
    if not env_mode:
        print(
            "missing required --env-mode local|dev (or LINGOSPEAK_ENV_MODE); there is no default environment",
            file=sys.stderr,
        )
        return 2
    if not args.url:
        print(
            "missing required --url / LIVEKIT_URL (isolated dev or local SFU only)", file=sys.stderr
        )
        return 2
    if not _is_isolated_url(args.url, env_mode):
        shown = (
            args.url
            if not _has_forbidden_url_chars(args.url)
            else "<redacted: forbidden characters>"
        )
        print(
            f"refusing non-isolated SFU --url for {env_mode} mode (approved loopback or dev SFU only): {shown}",
            file=sys.stderr,
        )
        return 2
    credentials, refusal = _read_bound_credentials(env_mode)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    package = args.package or os.environ.get("LINGOSPEAK_AVATAR_PACKAGE", "")
    if not package:
        print("missing required environment names: LINGOSPEAK_AVATAR_PACKAGE", file=sys.stderr)
        return 2
    https_url = _derived_https_url(args.url)

    stamp = str(int(time.time()))
    run_id_value = getattr(args, "run_id", None) or f"live-integration-{stamp}"
    helper_path = (
        os.environ.get("LINGOSPEAK_HELPER_BIN") or shutil.which("lingospeak-avatar-helper") or ""
    )
    helper_digest_value = path_digest(helper_path) if helper_path else ""
    avatar_digest_value = path_digest(package)
    parsed_target = _parse_target_url(args.url)
    run_digest_value = _run_digest(
        env_mode=env_mode,
        host=parsed_target[1] if parsed_target else "",
        avatar_digest=avatar_digest_value,
        helper_digest=helper_digest_value,
        labels=["solo"] if args.solo else ["solo", "pair-a", "pair-b"],
    )
    common = dict(
        url=args.url,
        https_url=https_url,
        agent_key=credentials["agent_key"],
        agent_secret=credentials["agent_secret"],
        api_key=credentials["api_key"],
        api_secret=credentials["api_secret"],
        package=package,
    )
    results = []
    results.append(
        await run_scenario(
            "solo",
            f"lingospeak-plugin-test-{stamp}-solo",
            measure_seconds=10.0,
            segment_seconds=3.0,
            **common,
        )
    )
    if not args.solo:
        pair = await asyncio.gather(
            run_scenario(
                "pair-a",
                f"lingospeak-plugin-test-{stamp}-a",
                measure_seconds=5.0,
                segment_seconds=2.0,
                **common,
            ),
            run_scenario(
                "pair-b",
                f"lingospeak-plugin-test-{stamp}-b",
                measure_seconds=5.0,
                segment_seconds=2.0,
                **common,
            ),
        )
        results.extend(pair)
    print(json.dumps({"scenarios": results}, indent=2))
    jsonl_path = getattr(args, "jsonl", None)
    if jsonl_path:
        try:
            write_jsonl_records(
                jsonl_path,
                build_jsonl_records(
                    results,
                    run_id=run_id_value,
                    run_digest=run_digest_value,
                    helper_digest=helper_digest_value,
                    avatar_digest=avatar_digest_value,
                    emitted_at_ms=int(time.time() * 1000),
                ),
            )
        except OSError as exc:
            print(f"failed to write --jsonl {jsonl_path}: {exc}", file=sys.stderr)
            return 2
    return 1 if any(_result_failed(r) for r in results) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.environ.get("LIVEKIT_URL", ""),
        help="isolated dev or local SFU URL (required; no production default)",
    )
    parser.add_argument(
        "--env-mode",
        choices=ENV_MODES,
        default=None,
        help="local (loopback only) or dev (allowlisted dev SFU only); required, no default",
    )
    parser.add_argument("--package", default=None, help="defaults to LINGOSPEAK_AVATAR_PACKAGE")
    parser.add_argument(
        "--solo", action="store_true", help="run only the single-room 10 s scenario"
    )
    parser.add_argument(
        "--jsonl", default=None, help="also write one v2 envelope JSON line per scenario result"
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="run id for JSONL envelopes (default: live-integration-<stamp>)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LINGOSPEAK_LOG", "WARNING"))
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
