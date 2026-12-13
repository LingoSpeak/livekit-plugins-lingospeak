"""Live integration proof for livekit-plugins-lingospeak against a real SFU.

Manual script, not a unit test. For each scenario it mints its own room tokens
in-process from the Fort-materialized environment names (`LSW_LIVEKIT_AGENT_API_KEY`,
`LSW_LIVEKIT_AGENT_API_SECRET` for join tokens, `LSW_LIVEKIT_API_KEY` and
`LSW_LIVEKIT_API_SECRET` for the room-delete API; values are never printed), joins
three roles per room (test agent streaming TTS segments with
`DataStreamAudioOutput`, the plugin worker, and an independent subscriber), and
reports what the subscriber actually received over a measured window. Rooms are
deleted through the LiveKit API afterwards, pass or fail.

Run under the Fort wrapper so the secrets arrive as environment names only, against
an isolated dev or local SFU only (never the production host), e.g.:

    fort run --repo lingospeak-web --env dev --mode env --ttl 10m \
      --keys LSW_LIVEKIT_AGENT_API_KEY,LSW_LIVEKIT_AGENT_API_SECRET,LSW_LIVEKIT_API_KEY,LSW_LIVEKIT_API_SECRET \
      -- .venv/bin/python tests/live_integration.py --url ws://127.0.0.1:7880

with `LINGOSPEAK_AVATAR_PACKAGE` and `LINGOSPEAK_HELPER_BIN` set to the Maria
package and the built helper binary. The URL is required (see `--url` /
`LIVEKIT_URL`); there is no baked-in default, and the production host is refused
before any network I/O. Exit status is nonzero on any failed check.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
from array import array
from urllib.parse import urlparse

from livekit import rtc
from livekit.agents.voice.avatar import DataStreamAudioOutput
from livekit.api import AccessToken, DeleteRoomRequest, LiveKitAPI, VideoGrants

from livekit.plugins.lingospeak import AvatarWorker, LingospeakAvatarConfig
from livekit.plugins.lingospeak._resample import float_to_int16_bytes

AVATAR_IDENTITY = "lingospeak-avatar"
AGENT_IDENTITY = "lingospeak-test-agent"
SEGMENT_RATE = 24000


def mint(api_key: str, api_secret: str, identity: str, room: str, *, publish: bool, agent: bool = False) -> str:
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
            gate
            * (
                0.30 * math.sin(2 * math.pi * 300 * t)
                + 0.15 * math.sin(2 * math.pi * 900 * t)
            )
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
            if self.first_video_at is None:
                self.first_video_at = time.monotonic()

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
        await worker.start(url=url, token=mint(agent_key, agent_secret, AVATAR_IDENTITY, room, publish=True))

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


def _is_isolated_url(url: str) -> bool:
    """True only for a loopback URL or a host with a dev label in its name."""
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    return any("dev" in label for label in host.split("."))


async def main_async(args) -> int:
    if not args.url:
        print("missing required --url / LIVEKIT_URL (isolated dev or local SFU only)", file=sys.stderr)
        return 2
    if not _is_isolated_url(args.url):
        print(f"refusing non-isolated SFU --url (dev or loopback only): {args.url}", file=sys.stderr)
        return 2
    agent_key = os.environ.get("LSW_LIVEKIT_AGENT_API_KEY", "")
    agent_secret = os.environ.get("LSW_LIVEKIT_AGENT_API_SECRET", "")
    api_key = os.environ.get("LSW_LIVEKIT_API_KEY", "")
    api_secret = os.environ.get("LSW_LIVEKIT_API_SECRET", "")
    package = args.package or os.environ.get("LINGOSPEAK_AVATAR_PACKAGE", "")
    missing = [
        name
        for name, value in [
            ("LSW_LIVEKIT_AGENT_API_KEY", agent_key),
            ("LSW_LIVEKIT_AGENT_API_SECRET", agent_secret),
            ("LSW_LIVEKIT_API_KEY", api_key),
            ("LSW_LIVEKIT_API_SECRET", api_secret),
            ("LINGOSPEAK_AVATAR_PACKAGE", package),
        ]
        if not value
    ]
    if args.url.startswith("wss://"):
        https_url = "https://" + args.url[len("wss://") :]
    elif args.url.startswith("ws://"):
        https_url = "http://" + args.url[len("ws://") :]
    else:
        https_url = args.url
    if missing:
        print(f"missing required environment names: {', '.join(missing)}", file=sys.stderr)
        return 2

    stamp = str(int(time.time()))
    common = dict(
        url=args.url,
        https_url=https_url,
        agent_key=agent_key,
        agent_secret=agent_secret,
        api_key=api_key,
        api_secret=api_secret,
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
    if args.solo:
        print(json.dumps({"scenarios": results}, indent=2))
        return 1 if any(_result_failed(r) for r in results) else 0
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
    return 1 if any(_result_failed(r) for r in results) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.environ.get("LIVEKIT_URL", ""),
        help="isolated dev or local SFU URL (required; no production default)",
    )
    parser.add_argument("--package", default=None, help="defaults to LINGOSPEAK_AVATAR_PACKAGE")
    parser.add_argument("--solo", action="store_true", help="run only the single-room 10 s scenario")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LINGOSPEAK_LOG", "WARNING"))
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
