"""Real-SFU two-agent integration test for the standalone-worker wire contract.

P0.1 and P1.3 pinned sender binding against a fake room using the real
livekit-agents 1.9.2 receiver. This test replaces the fake room with a real
local `livekit-server` (prebuilt binary, loopback only): two agent
participants join one room, the unbound agent streams a full segment and
calls the interrupt RPC, and only the bound agent's audio may drive the
avatar. The avatar participant runs the real `_make_runner` (receiver,
generator, track publisher) against an in-memory engine, so the test needs
no companion renderer binary or avatar package; the SFU, byte streams,
RPCs and published tracks are real.

The test skips cleanly when no `livekit-server` binary is present (set
`LIVEKIT_SERVER_BIN` or put the binary on PATH). The API key and secret are
generated per run for the throwaway local server and are asserted absent
from every participant's metadata and attributes. Ports default to a free
block inside 21400-21499; set `LIVEKIT_SERVER_PORT` to pin the signalling
port (CI). Set `LIVEKIT_SERVER_BIN` to point at a prebuilt server binary.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import DataStreamAudioOutput
from livekit.api import AccessToken, VideoGrants

from livekit.plugins.lingospeak import (
    RPC_CLEAR_BUFFER,
    RPC_PLAYBACK_SCHEDULED,
    RPC_PLAYBACK_STARTED,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak.avatar import FRAME_SECONDS, _make_runner
from livekit.plugins.lingospeak._resample import float_to_int16_bytes
from test_listening_state import FakeAgentSession, assert_helper_at_least_required_version
from examples.wire_sender import (
    interrupt_reply,
    register_playback_handlers,
    stream_reply,
)
from test_unit import FakeEngine

BOUND = "agent-bound"
OTHER = "agent-other"
OBSERVER = "observer-1"
AVATAR = "lingospeak-avatar"
OTHER_RATE = 24000
OTHER_SECONDS = 1.0
BOUND_RATE = 16000
BOUND_SECONDS = 0.4
REST_BOUND = "snd_restbound"
REST_OTHER = "snd_restother"
REST_VIEWER = "viewer-rest"


def server_binary() -> str | None:
    """The livekit-server binary from `LIVEKIT_SERVER_BIN` or PATH, else None."""
    configured = os.environ.get("LIVEKIT_SERVER_BIN")
    if configured:
        return configured if Path(configured).is_file() else None
    return shutil.which("livekit-server")


def _port_free(port: int, *, tcp: bool) -> bool:
    kind = socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM
    sock = socket.socket(socket.AF_INET, kind)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def allocate_ports() -> tuple[int, int, int, int]:
    """Returns (signalling, udp_first, udp_last, rtc_tcp) free ports.

    Pins to `LIVEKIT_SERVER_PORT` plus the next four ports when set;
    otherwise scans for a free six-port block. Locally the block stays
    inside 21400-21499.
    """
    pinned = os.environ.get("LIVEKIT_SERVER_PORT")
    if pinned:
        base = int(pinned)
        candidates = [base, base + 1, base + 2, base + 3, base + 4, base + 5]
        for index, port in enumerate(candidates):
            if not _port_free(port, tcp=index in (0, 5)):
                raise RuntimeError(f"port {port} pinned by LIVEKIT_SERVER_PORT is in use")
        return base, base + 1, base + 4, base + 5
    start = 21400 + (os.getpid() % 40)
    ordered = list(range(start, 21495)) + list(range(21400, start))
    for base in ordered:
        if all(_port_free(base + i, tcp=i in (0, 5)) for i in range(6)):
            return base, base + 1, base + 4, base + 5
    raise RuntimeError("no free six-port block in 21400-21499 for the local LiveKit server")


class RecordingEngine(FakeEngine):
    """FakeEngine that records every feed and holds one frame back.

    Holding the last pumped frame mirrors the real engine's tail marking:
    `flush_tail` can still flag that held frame `ends_reply` even when the
    input was fully drained before the segment end arrived.
    """

    def __init__(self) -> None:
        super().__init__()
        self.feeds: list[tuple[int, int]] = []
        self._held = None
        self._tail = False

    def feed(self, samples: array, sample_rate: int) -> None:
        self.feeds.append((len(samples), sample_rate))
        super().feed(samples, sample_rate)

    def flush_tail(self) -> None:
        self._tail = True
        super().flush_tail()

    def interrupt(self, presented=None) -> None:
        self._held = None
        self._tail = False
        super().interrupt(presented)

    def pump_frames(self, presented=None) -> list:
        frames = super().pump_frames(presented)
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


def mint_token(api_key: str, api_secret: str, identity: str, room: str, **grants) -> str:
    """Mints one room token. Publish-only media for the avatar is the caller's grants."""
    video_grants = VideoGrants(room_join=True, room=room, **grants)
    return (
        AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(identity)
        .with_grants(video_grants)
        .to_jwt()
    )


def decode_grants(token: str) -> dict:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))["video"]


class TrackCounter:
    """Counts the avatar tracks one subscribing participant actually receives."""

    def __init__(self) -> None:
        self.video_frames = 0
        self.audio_frames = 0
        self.loud_audio_samples = 0
        self.codecs: list[str] = []
        self.kinds: list[str] = []
        self.first_video_at_ms: int | None = None
        self._tasks: list[asyncio.Task] = []

    def on_track_subscribed(self, track, publication, participant) -> None:
        if participant.identity != AVATAR:
            return
        self.codecs.append(getattr(publication, "mime_type", "") or "")
        kind_names = {
            rtc.TrackKind.KIND_AUDIO: "audio",
            rtc.TrackKind.KIND_VIDEO: "video",
        }
        self.kinds.append(kind_names.get(track.kind, str(track.kind).lower()))
        if track.kind == rtc.TrackKind.KIND_VIDEO:
            self._tasks.append(asyncio.create_task(self._count_video(rtc.VideoStream(track))))
        elif track.kind == rtc.TrackKind.KIND_AUDIO:
            self._tasks.append(asyncio.create_task(self._count_audio(rtc.AudioStream(track))))

    async def _count_video(self, stream) -> None:
        async for frame in stream:
            self.video_frames += 1
            if self.first_video_at_ms is None:
                # Idle frames flow before any speech, so stamp only the
                # first speech frame: FakeEngine speech frames are solid
                # gray by frame index, idle frames are solid 255.
                # VideoStream yields events wrapping the decoded frame.
                data = getattr(getattr(frame, "frame", frame), "data", None)
                if data:
                    try:
                        first_byte = data[0]
                    except Exception:
                        first_byte = 255
                    if first_byte < 128:
                        self.first_video_at_ms = int(time.time() * 1000)

    async def _count_audio(self, stream) -> None:
        async for event in stream:
            frame = getattr(event, "frame", event)
            self.audio_frames += 1
            data = bytes(frame.data)
            values = array("h")
            values.frombytes(data[: len(data) - len(data) % 2])
            if values and max(abs(int(value)) for value in values) > 1000:
                self.loud_audio_samples += frame.samples_per_channel

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def tone(rate: int, seconds: float) -> array:
    return array(
        "f",
        (0.3 * math.sin(2 * math.pi * 300 * i / rate) for i in range(int(rate * seconds))),
    )


async def wait_until(predicate, timeout: float, what: str) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.1)
    return False


def assert_no_secrets(participants, secrets_to_hide: list[str]) -> None:
    """No minted credential appears in any participant identity, name,
    metadata or attribute, and the avatar carries neither."""
    blob = json.dumps(
        [
            {
                "identity": participant.identity,
                "name": participant.name,
                "metadata": participant.metadata,
                "attributes": dict(participant.attributes),
            }
            for participant in participants
        ]
    )
    for secret in secrets_to_hide:
        assert secret and secret not in blob
    avatar = next(p for p in participants if p.identity == AVATAR)
    assert avatar.metadata == ""
    assert dict(avatar.attributes) == {}


def test_missing_server_binary_is_reported(monkeypatch):
    monkeypatch.setenv("LIVEKIT_SERVER_BIN", "/nonexistent/livekit-server")
    assert server_binary() is None


def test_server_command_is_loopback_only():
    argv, env = _server_command("livekit-server", Path("/tmp/livekit.yaml"))
    assert argv[argv.index("--bind") + 1] == "127.0.0.1"
    assert argv[argv.index("--node-ip") + 1] == "127.0.0.1"
    assert env["LIVEKIT_RTC_NODE_IP_IPV6"] == "::1"


def test_allocated_ports_stay_in_local_range(monkeypatch):
    monkeypatch.delenv("LIVEKIT_SERVER_PORT", raising=False)
    ws_port, udp_first, udp_last, tcp_port = allocate_ports()
    for port in (ws_port, udp_first, udp_last, tcp_port):
        assert 21400 <= port <= 21499


@pytest.mark.skipif(server_binary() is None, reason="no livekit-server binary present")
def test_real_sfu_only_bound_agent_drives_the_avatar():
    async def scenario() -> None:
        binary = server_binary()
        assert binary is not None
        with tempfile.TemporaryDirectory(prefix="lingospeak-real-sfu-") as tmp:
            process, url, api_key, api_secret = await _start_server(binary, Path(tmp))
            rooms: list[rtc.Room] = []
            runner = None
            generator = None
            counter = TrackCounter()
            try:
                room_name = f"real-sfu-{secrets.token_hex(4)}"
                other_room = rtc.Room()
                await other_room.connect(
                    url,
                    mint_token(
                        api_key,
                        api_secret,
                        OTHER,
                        room_name,
                        can_publish=False,
                        can_subscribe=True,
                        can_publish_data=True,
                    ),
                )
                rooms.append(other_room)

                bound_room = rtc.Room()
                bound_room.on("track_subscribed", counter.on_track_subscribed)
                bound_token = mint_token(
                    api_key,
                    api_secret,
                    BOUND,
                    room_name,
                    can_publish=False,
                    can_subscribe=True,
                    can_publish_data=True,
                )
                await bound_room.connect(url, bound_token)
                rooms.append(bound_room)

                avatar_token = mint_token(
                    api_key,
                    api_secret,
                    AVATAR,
                    room_name,
                    can_publish=True,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                avatar_grants = decode_grants(avatar_token)
                assert avatar_grants["canPublish"] is True
                assert avatar_grants["canSubscribe"] is False
                assert avatar_grants["canPublishData"] is True

                started: dict[str, list[str]] = {BOUND: [], OTHER: []}
                for identity, agent_room in ((BOUND, bound_room), (OTHER, other_room)):

                    def record_started(data, identity=identity):
                        started[identity].append(data.caller_identity)
                        return "ok"

                    agent_room.local_participant.register_rpc_method(
                        RPC_PLAYBACK_STARTED, record_started
                    )

                engine = RecordingEngine()
                config = LingospeakAvatarConfig(
                    avatar_package="unused", identity=AVATAR, sender_identity=BOUND
                )
                avatar_room = rtc.Room()
                await avatar_room.connect(url, avatar_token)
                rooms.append(avatar_room)
                runner, _receiver, generator = _make_runner(avatar_room, config, engine=engine)
                await runner.start()

                assert await wait_until(
                    lambda: (
                        AVATAR in bound_room.remote_participants
                        and len(bound_room.remote_participants[AVATAR].track_publications) > 0
                    ),
                    20,
                    "avatar publications visible to the bound agent",
                )
                assert_no_secrets(
                    list(bound_room.remote_participants.values())
                    + [bound_room.local_participant, other_room.local_participant],
                    [api_key, api_secret, bound_token, avatar_token],
                )
                assert bound_room.local_participant.track_publications == {}
                assert other_room.local_participant.track_publications == {}

                rejected = await other_room.local_participant.perform_rpc(
                    destination_identity=AVATAR,
                    method=RPC_CLEAR_BUFFER,
                    payload="",
                    response_timeout=10.0,
                )
                assert rejected == "reject"
                assert engine.interrupts == 0

                finished: dict[str, list] = {BOUND: [], OTHER: []}

                async def send_segment(agent_room, identity, rate, seconds):
                    output = DataStreamAudioOutput(
                        agent_room, destination_identity=AVATAR, sample_rate=rate
                    )
                    output.on(
                        "playback_finished",
                        lambda event: finished[identity].append(event),
                    )
                    segment = tone(rate, seconds)
                    per_chunk = rate // 10
                    for offset in range(0, len(segment), per_chunk):
                        piece = segment[offset : offset + per_chunk]
                        await output.capture_frame(
                            rtc.AudioFrame(float_to_int16_bytes(piece), rate, 1, len(piece))
                        )
                    output.flush()
                    return output

                await send_segment(other_room, OTHER, OTHER_RATE, OTHER_SECONDS)
                await asyncio.sleep(2.0)
                assert engine.feeds == []
                assert generator.stats["segments"] == 0
                assert engine.interrupts == 0
                assert started[BOUND] == [] and started[OTHER] == []
                assert finished[BOUND] == [] and finished[OTHER] == []

                await send_segment(bound_room, BOUND, BOUND_RATE, BOUND_SECONDS)
                assert await wait_until(
                    lambda: started[BOUND] == [AVATAR], 20, "playback_started from the avatar"
                )
                assert await wait_until(
                    lambda: len(finished[BOUND]) == 1, 20, "playback_finished from the avatar"
                )
                assert finished[BOUND][0].interrupted is False
                assert finished[OTHER] == [] and started[OTHER] == []
                assert sum(count for count, _rate in engine.feeds) == int(
                    BOUND_RATE * BOUND_SECONDS
                )
                assert {rate for _count, rate in engine.feeds} == {BOUND_RATE}
                assert generator.stats["segments"] == 1
                assert await wait_until(
                    lambda: (
                        counter.video_frames >= 5
                        and counter.loud_audio_samples >= int(48000 * BOUND_SECONDS * 0.5)
                    ),
                    20,
                    "avatar audio and video received by the bound agent",
                )
                assert any("H264" in codec for codec in counter.codecs)

                accepted = await bound_room.local_participant.perform_rpc(
                    destination_identity=AVATAR,
                    method=RPC_CLEAR_BUFFER,
                    payload="",
                    response_timeout=10.0,
                )
                assert accepted == "ok"
                assert await wait_until(
                    lambda: engine.interrupts >= 1, 10, "engine interrupt from the bound clear"
                )
                assert_no_secrets(
                    list(bound_room.remote_participants.values()),
                    [api_key, api_secret, bound_token, avatar_token],
                )
            finally:
                await counter.close()
                if runner is not None:
                    await runner.aclose()
                if generator is not None:
                    await generator.aclose()
                for room in rooms:
                    if room.isconnected():
                        await room.disconnect()
                stop_server(process)

    asyncio.run(scenario())


@pytest.mark.skipif(server_binary() is None, reason="no livekit-server binary present")
def test_rest_sender_token_drives_avatar_on_real_sfu():
    """A publish-data-only sender token drives the avatar on a real SFU.

    P4.3 S1 (issue 69): the least-privilege REST sender grant set
    (`canSubscribe` false, `canPublish` false, `canPublishData` true)
    must stream the frozen byte-stream contract with no Agents
    framework and no track publish or subscribe. Playback RPCs ride
    the data channel, so the bound sender still receives them and its
    clear still lands, with subscribe off. A separate subscribing
    viewer carries the track-level assertions.
    An unbound sender with identical grants is ignored; the bound sender
    gets playback notifications and can interrupt its own segment.
    """

    async def scenario() -> None:
        binary = server_binary()
        assert binary is not None
        with tempfile.TemporaryDirectory(prefix="lingospeak-rest-sfu-") as tmp:
            process, url, api_key, api_secret = await _start_server(binary, Path(tmp))
            rooms: list[rtc.Room] = []
            runner = None
            generator = None
            counter = TrackCounter()
            try:
                room_name = f"real-sfu-rest-{secrets.token_hex(4)}"
                sender_grants = {
                    "can_publish": False,
                    "can_subscribe": False,
                    "can_publish_data": True,
                }

                bound_room = rtc.Room()
                bound_token = mint_token(
                    api_key, api_secret, REST_BOUND, room_name, **sender_grants
                )
                await bound_room.connect(url, bound_token)
                rooms.append(bound_room)

                other_room = rtc.Room()
                other_token = mint_token(
                    api_key, api_secret, REST_OTHER, room_name, **sender_grants
                )
                await other_room.connect(url, other_token)
                rooms.append(other_room)

                viewer_room = rtc.Room()
                viewer_room.on("track_subscribed", counter.on_track_subscribed)
                viewer_token = mint_token(
                    api_key,
                    api_secret,
                    REST_VIEWER,
                    room_name,
                    can_publish=False,
                    can_subscribe=True,
                    can_publish_data=True,
                )
                await viewer_room.connect(url, viewer_token)
                rooms.append(viewer_room)

                for token in (bound_token, other_token):
                    grants = decode_grants(token)
                    assert grants["roomJoin"] is True
                    assert grants["canSubscribe"] is False
                    assert grants["canPublish"] is False
                    assert grants["canPublishData"] is True

                events: dict[str, list[tuple[str, object]]] = {
                    REST_BOUND: [],
                    REST_OTHER: [],
                }

                def make_handlers(identity: str):
                    def on_started(data):
                        events[identity].append(("started", data.caller_identity))
                        return "ok"

                    def on_finished(data):
                        payload = json.loads(data.payload) if data.payload else {}
                        events[identity].append(("finished", payload))
                        return "ok"

                    return on_started, on_finished

                bound_started, bound_finished = make_handlers(REST_BOUND)
                register_playback_handlers(bound_room, bound_started, bound_finished)
                other_started, other_finished = make_handlers(REST_OTHER)
                register_playback_handlers(other_room, other_started, other_finished)

                avatar_token = mint_token(
                    api_key,
                    api_secret,
                    AVATAR,
                    room_name,
                    can_publish=True,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                engine = RecordingEngine()
                config = LingospeakAvatarConfig(
                    avatar_package="unused", identity=AVATAR, sender_identity=REST_BOUND
                )
                avatar_room = rtc.Room()
                await avatar_room.connect(url, avatar_token)
                rooms.append(avatar_room)
                runner, _receiver, generator = _make_runner(avatar_room, config, engine=engine)
                await runner.start()

                assert await wait_until(
                    lambda: (
                        AVATAR in viewer_room.remote_participants
                        and len(viewer_room.remote_participants[AVATAR].track_publications) > 0
                    ),
                    20,
                    "avatar publications visible to the subscribing viewer",
                )
                assert bound_room.local_participant.track_publications == {}
                assert other_room.local_participant.track_publications == {}

                pcm = float_to_int16_bytes(tone(BOUND_RATE, BOUND_SECONDS))
                chunks = [pcm[i : i + 3200] for i in range(0, len(pcm), 3200)]

                async def byte_chunks():
                    for chunk in chunks:
                        yield chunk

                await stream_reply(
                    other_room,
                    byte_chunks(),
                    sample_rate=BOUND_RATE,
                    destination_identity=AVATAR,
                )
                rejected = await interrupt_reply(other_room, destination_identity=AVATAR)
                assert rejected == "reject"
                assert events[REST_OTHER] == []
                assert engine.interrupts == 0

                await stream_reply(
                    bound_room,
                    byte_chunks(),
                    sample_rate=BOUND_RATE,
                    destination_identity=AVATAR,
                )
                assert await wait_until(
                    lambda: len([e for e in events[REST_BOUND] if e[0] == "finished"]) == 1,
                    20,
                    "playback_finished for the bound sender segment",
                )
                assert events[REST_BOUND][0] == ("started", AVATAR)
                finished_payload = events[REST_BOUND][1][1]
                assert finished_payload["interrupted"] is False
                assert events[REST_OTHER] == []
                assert sum(count for count, _rate in engine.feeds) == int(
                    BOUND_RATE * BOUND_SECONDS
                )
                assert {rate for _count, rate in engine.feeds} == {BOUND_RATE}
                assert generator.stats["segments"] == 1
                assert await wait_until(
                    lambda: (
                        counter.video_frames > 0
                        and counter.loud_audio_samples >= int(48000 * BOUND_SECONDS * 0.5)
                    ),
                    20,
                    "avatar audio and video received by the subscribing viewer",
                )
                assert any("H264" in codec for codec in counter.codecs)
                assert events[REST_OTHER] == []

                queue: asyncio.Queue = asyncio.Queue()

                async def queued_chunks():
                    while True:
                        chunk = await queue.get()
                        if chunk is None:
                            return
                        yield chunk

                stream_task = asyncio.create_task(
                    stream_reply(
                        bound_room,
                        queued_chunks(),
                        sample_rate=BOUND_RATE,
                        destination_identity=AVATAR,
                    )
                )
                feeds_before = sum(count for count, _rate in engine.feeds)
                audio_before = generator.stats["audio_frames_yielded"]
                for chunk in chunks:
                    await queue.put(chunk)
                # Wait until every sample of this segment has been fed,
                # not just the first piece: chunks still in transit or in
                # the receiver buffer at clear time would otherwise be
                # pushed after the interrupt, open a fresh segment, and
                # emit a stray playback_started after playback_finished.
                assert await wait_until(
                    lambda: (
                        sum(count for count, _rate in engine.feeds)
                        == feeds_before + int(BOUND_RATE * BOUND_SECONDS)
                    ),
                    20,
                    "second segment samples reached the engine",
                )
                # Also wait until the iterator has yielded this
                # segment's audio frames: a speech frame already popped
                # and pacing when the clear lands is yielded after it,
                # and the runner then emits a stray playback_started
                # after playback_finished. RecordingEngine holds the
                # final frame back until the tail flush, so mid-segment
                # at most expected - 1 frames are yielded; the held
                # frame is dropped by the engine interrupt, never
                # yielded. Reaching expected - 1 therefore means no
                # speech frame is in flight at the clear.
                assert await wait_until(
                    lambda: (
                        generator.stats["audio_frames_yielded"]
                        >= audio_before + round(BOUND_SECONDS / FRAME_SECONDS) - 1
                    ),
                    20,
                    "second segment audio frames yielded",
                )
                interrupts_before = engine.interrupts
                unbound_rejected = await interrupt_reply(other_room, destination_identity=AVATAR)
                assert unbound_rejected == "reject"
                assert engine.interrupts == interrupts_before
                assert events[REST_OTHER] == []
                assert [kind for kind, _payload in events[REST_BOUND]] == [
                    "started",
                    "finished",
                    "started",
                ]
                accepted = await interrupt_reply(bound_room, destination_identity=AVATAR)
                assert accepted == "ok"
                await queue.put(None)
                await stream_task
                assert await wait_until(
                    lambda: len([e for e in events[REST_BOUND] if e[0] == "finished"]) == 2,
                    20,
                    "interrupted playback_finished for the bound sender",
                )
                assert events[REST_BOUND][2] == ("started", AVATAR)
                assert events[REST_BOUND][3][1]["interrupted"] is True
                assert [kind for kind, _payload in events[REST_BOUND]] == [
                    "started",
                    "finished",
                    "started",
                    "finished",
                ]
                # The finished RPC is emitted by the generator iterator
                # from the synchronous _interrupt_local state, while the
                # segment-end engine interrupt runs on the engine executor
                # after the receiver's interrupted end. The RPC therefore
                # does not order the second interrupt, so wait for the
                # exact count instead of reading it at RPC arrival.
                assert await wait_until(
                    lambda: engine.interrupts == interrupts_before + 2,
                    20,
                    "both bound-clear engine interrupts landed",
                )
                assert engine.interrupts == interrupts_before + 2
                assert events[REST_OTHER] == []

                assert_no_secrets(
                    list(bound_room.remote_participants.values())
                    + [
                        bound_room.local_participant,
                        other_room.local_participant,
                        viewer_room.local_participant,
                        avatar_room.local_participant,
                    ],
                    [
                        api_key,
                        api_secret,
                        bound_token,
                        other_token,
                        viewer_token,
                        avatar_token,
                    ],
                )
            finally:
                await counter.close()
                if runner is not None:
                    await runner.aclose()
                if generator is not None:
                    await generator.aclose()
                for room in rooms:
                    if room.isconnected():
                        await room.disconnect()
                stop_server(process)

    asyncio.run(scenario())


@pytest.mark.skipif(server_binary() is None, reason="no livekit-server binary present")
def test_real_sfu_datastream_sender_set_state_reaches_real_helper():
    """Datastream sender auto-wiring reaches the standalone worker.

    The bound agent attaches a sender session to a fake AgentSession; the
    standalone worker runs the real helper against the Maria
    package (both from the environment, skipped when absent). Emitting
    user/agent state on the sender must land as generator state on the
    worker, and the helper READY payload must report the state cap.
    """
    helper_bin = os.environ.get("LINGOSPEAK_HELPER_BIN")
    avatar_package = os.environ.get("LINGOSPEAK_AVATAR_PACKAGE")
    if not helper_bin or not avatar_package:
        pytest.skip("LINGOSPEAK_HELPER_BIN / LINGOSPEAK_AVATAR_PACKAGE not set")

    async def scenario() -> None:
        binary = server_binary()
        assert binary is not None
        with tempfile.TemporaryDirectory(prefix="lingospeak-real-sfu-state-") as tmp:
            process, url, api_key, api_secret = await _start_server(binary, Path(tmp))
            rooms: list[rtc.Room] = []
            runner = None
            generator = None
            sender = None
            try:
                room_name = f"real-sfu-state-{secrets.token_hex(4)}"
                bound_room = rtc.Room()
                await bound_room.connect(
                    url,
                    mint_token(
                        api_key,
                        api_secret,
                        BOUND,
                        room_name,
                        can_publish=False,
                        can_subscribe=True,
                        can_publish_data=True,
                    ),
                )
                rooms.append(bound_room)

                avatar_token = mint_token(
                    api_key,
                    api_secret,
                    AVATAR,
                    room_name,
                    can_publish=True,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                config = LingospeakAvatarConfig(
                    avatar_package=avatar_package,
                    encoder_resource=os.environ.get("LINGOSPEAK_ENCODER_RESOURCE"),
                    helper_binary=helper_bin,
                    identity=AVATAR,
                    sender_identity=BOUND,
                )
                avatar_room = rtc.Room()
                await avatar_room.connect(url, avatar_token)
                rooms.append(avatar_room)
                runner, _receiver, generator = _make_runner(avatar_room, config)
                await runner.start()

                engine = generator._engine
                assert_helper_at_least_required_version(engine.helper_version)
                assert engine._state_supported

                assert await wait_until(
                    lambda: (
                        AVATAR in bound_room.remote_participants
                        and len(bound_room.remote_participants[AVATAR].track_publications) > 0
                    ),
                    20,
                    "avatar publications visible to the bound agent",
                )

                agent_session = FakeAgentSession()
                sender = LingospeakAvatarSession(LingospeakAvatarConfig(identity=AVATAR))
                sender.create_audio_output(bound_room)
                sender.attach_to_agent_session(agent_session, bound_room)

                agent_session.emit_user_state("speaking")
                assert await wait_until(
                    lambda: generator.current_state == "listening",
                    20,
                    "listening state reached the standalone worker",
                )

                agent_session.emit_user_state("listening")
                agent_session.emit_agent_state("thinking")
                assert await wait_until(
                    lambda: generator.current_state == "thinking",
                    20,
                    "thinking state reached the standalone worker",
                )

                agent_session.emit_agent_state("speaking")
                assert await wait_until(
                    lambda: generator.current_state == "idle",
                    20,
                    "idle state reached the standalone worker",
                )
            finally:
                if sender is not None:
                    try:
                        sender.detach_from_agent_session()
                    except Exception:
                        pass
                if runner is not None:
                    await runner.aclose()
                if generator is not None:
                    await generator.aclose()
                for room in rooms:
                    if room.isconnected():
                        await room.disconnect()
                stop_server(process)

    asyncio.run(scenario())


async def _capture_tone(output, rate: int, seconds: float, *, pace: float = 0.0) -> None:
    """Streams tone as 100 ms frames through a sender output, then flushes."""
    segment = tone(rate, seconds)
    per_chunk = rate // 10
    for offset in range(0, len(segment), per_chunk):
        piece = segment[offset : offset + per_chunk]
        await output.capture_frame(rtc.AudioFrame(float_to_int16_bytes(piece), rate, 1, len(piece)))
        if pace:
            await asyncio.sleep(pace)
    output.flush()


@pytest.mark.skipif(server_binary() is None, reason="no livekit-server binary present")
def test_real_sfu_customer_playback_publishes_no_audio():
    async def scenario() -> None:
        binary = server_binary()
        assert binary is not None
        with tempfile.TemporaryDirectory(prefix="lingospeak-real-sfu-customer-") as tmp:
            process, url, api_key, api_secret = await _start_server(binary, Path(tmp))
            rooms: list[rtc.Room] = []
            runner = None
            generator = None
            counter = TrackCounter()
            try:
                room_name = f"real-sfu-customer-{secrets.token_hex(4)}"

                observer_room = rtc.Room()
                observer_room.on("track_subscribed", counter.on_track_subscribed)
                await observer_room.connect(
                    url,
                    mint_token(
                        api_key,
                        api_secret,
                        OBSERVER,
                        room_name,
                        can_publish=False,
                        can_subscribe=True,
                        can_publish_data=False,
                    ),
                )
                rooms.append(observer_room)

                bound_token = mint_token(
                    api_key,
                    api_secret,
                    BOUND,
                    room_name,
                    can_publish=False,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                bound_grants = decode_grants(bound_token)
                assert bound_grants["canPublish"] is False
                assert bound_grants["canSubscribe"] is False
                assert bound_grants["canPublishData"] is True
                bound_room = rtc.Room()
                await bound_room.connect(url, bound_token)
                rooms.append(bound_room)

                other_schedules: list[str] = []

                def record_other_schedule(data):
                    other_schedules.append(data.caller_identity)
                    return "ok"

                other_room = rtc.Room()
                other_token = mint_token(
                    api_key,
                    api_secret,
                    OTHER,
                    room_name,
                    can_publish=False,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                await other_room.connect(url, other_token)
                rooms.append(other_room)
                other_room.local_participant.register_rpc_method(
                    RPC_PLAYBACK_SCHEDULED, record_other_schedule
                )

                avatar_token = mint_token(
                    api_key,
                    api_secret,
                    AVATAR,
                    room_name,
                    can_publish=True,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                avatar_grants = decode_grants(avatar_token)
                assert avatar_grants["canPublish"] is True
                assert avatar_grants["canSubscribe"] is False
                assert avatar_grants["canPublishData"] is True

                engine = RecordingEngine()
                config = LingospeakAvatarConfig(
                    avatar_package="unused",
                    identity=AVATAR,
                    sender_identity=BOUND,
                    publish_audio=False,
                    fps=25.0,
                )
                avatar_room = rtc.Room()
                await avatar_room.connect(url, avatar_token)
                rooms.append(avatar_room)
                runner, _receiver, generator = _make_runner(avatar_room, config, engine=engine)
                await runner.start()

                assert await wait_until(
                    lambda: (
                        AVATAR in observer_room.remote_participants
                        and len(observer_room.remote_participants[AVATAR].track_publications) > 0
                    ),
                    20,
                    "avatar publications visible to the observer",
                )
                assert_no_secrets(
                    list(observer_room.remote_participants.values())
                    + [
                        observer_room.local_participant,
                        bound_room.local_participant,
                        other_room.local_participant,
                        avatar_room.local_participant,
                    ],
                    [api_key, api_secret, bound_token, other_token, avatar_token],
                )

                sender = LingospeakAvatarSession(LingospeakAvatarConfig(identity=AVATAR))
                scheduled: list = []
                sender.on("playback_scheduled", scheduled.append)
                output = sender.create_audio_output(bound_room, sample_rate=BOUND_RATE)
                assert output.on_play_at is not None
                started: list = []
                finished: list = []
                output.on("playback_started", started.append)
                output.on("playback_finished", finished.append)

                other_output = DataStreamAudioOutput(
                    other_room, destination_identity=AVATAR, sample_rate=OTHER_RATE
                )
                await _capture_tone(other_output, OTHER_RATE, OTHER_SECONDS)
                assert engine.feeds == []
                assert generator.stats["segments"] == 0
                assert scheduled == []
                assert other_schedules == []

                await _capture_tone(output, BOUND_RATE, BOUND_SECONDS)
                # The stamp is part of the wait, not only of the asserts
                # after it: idle frames received before the reply can
                # satisfy the frame count, and the segment can finish
                # at the sender before the first speech frame has been
                # decoded here, so without it the wait can return while
                # first_video_at_ms is still unset.
                assert await wait_until(
                    lambda: (
                        len(scheduled) >= 10
                        and len(finished) == 1
                        and counter.video_frames >= 10
                        and counter.first_video_at_ms is not None
                    ),
                    20,
                    "customer playback schedules, finish and video on a real SFU",
                )

                assert len(scheduled) == 10
                assert [event.frame_index for event in scheduled] == list(range(10))
                assert len({event.segment_seq for event in scheduled}) == 1
                deltas = [
                    later.play_at_ms - earlier.play_at_ms
                    for earlier, later in zip(scheduled, scheduled[1:])
                ]
                assert all(20 <= delta <= 80 for delta in deltas)
                assert all(event.sample_rate == BOUND_RATE for event in scheduled)
                assert all(event.samples_per_frame == 640 for event in scheduled)

                assert counter.kinds == ["video"]
                assert counter.audio_frames == 0
                assert counter.loud_audio_samples == 0
                assert counter.video_frames >= 10
                assert other_schedules == []
                # Post hoc totals distinguish the senders by rate: an
                # unbound segment arriving late would feed at OTHER_RATE.
                assert sum(count for count, _rate in engine.feeds) == int(
                    BOUND_RATE * BOUND_SECONDS
                )
                assert {rate for _count, rate in engine.feeds} == {BOUND_RATE}
                assert generator.stats["segments"] == 1

                assert counter.first_video_at_ms is not None
                lead_observed = counter.first_video_at_ms - scheduled[0].play_at_ms
                # Measured loopback budget: lead_observed was 300-304 ms over
                # 5 runs (the 200 ms lead plus about 100 ms of encode, publish
                # and decode transit). 1000 ms keeps about 3x headroom over
                # that while a lead enlarged toward 1500 ms fails.
                assert 180 <= lead_observed <= 1000

                assert len(started) == 1
                assert len(finished) == 1
                assert finished[0].interrupted is False
                assert finished[0].playback_position == pytest.approx(0.4, abs=0.04)

                assert_no_secrets(
                    list(observer_room.remote_participants.values()),
                    [api_key, api_secret, bound_token, other_token, avatar_token],
                )
            finally:
                await counter.close()
                if runner is not None:
                    await runner.aclose()
                if generator is not None:
                    await generator.aclose()
                for room in rooms:
                    if room.isconnected():
                        await room.disconnect()
                stop_server(process)

    asyncio.run(scenario())


@pytest.mark.skipif(server_binary() is None, reason="no livekit-server binary present")
def test_real_sfu_customer_playback_interrupt_stops_schedule():
    async def scenario() -> None:
        binary = server_binary()
        assert binary is not None
        with tempfile.TemporaryDirectory(prefix="lingospeak-real-sfu-interrupt-") as tmp:
            process, url, api_key, api_secret = await _start_server(binary, Path(tmp))
            rooms: list[rtc.Room] = []
            runner = None
            generator = None
            try:
                room_name = f"real-sfu-interrupt-{secrets.token_hex(4)}"
                bound_token = mint_token(
                    api_key,
                    api_secret,
                    BOUND,
                    room_name,
                    can_publish=False,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                bound_grants = decode_grants(bound_token)
                assert bound_grants["canPublish"] is False
                assert bound_grants["canSubscribe"] is False
                assert bound_grants["canPublishData"] is True
                bound_room = rtc.Room()
                await bound_room.connect(url, bound_token)
                rooms.append(bound_room)

                avatar_token = mint_token(
                    api_key,
                    api_secret,
                    AVATAR,
                    room_name,
                    can_publish=True,
                    can_subscribe=False,
                    can_publish_data=True,
                )
                engine = RecordingEngine()
                config = LingospeakAvatarConfig(
                    avatar_package="unused",
                    identity=AVATAR,
                    sender_identity=BOUND,
                    publish_audio=False,
                    fps=25.0,
                )
                avatar_room = rtc.Room()
                await avatar_room.connect(url, avatar_token)
                rooms.append(avatar_room)
                runner, _receiver, generator = _make_runner(avatar_room, config, engine=engine)
                await runner.start()

                assert await wait_until(
                    lambda: (
                        AVATAR in bound_room.remote_participants
                        and len(bound_room.remote_participants[AVATAR].track_publications) > 0
                    ),
                    20,
                    "avatar publications visible to the bound agent",
                )

                sender = LingospeakAvatarSession(LingospeakAvatarConfig(identity=AVATAR))
                scheduled: list = []
                sender.on("playback_scheduled", scheduled.append)
                output = sender.create_audio_output(bound_room, sample_rate=BOUND_RATE)
                finished: list = []
                output.on("playback_finished", finished.append)

                segment = tone(BOUND_RATE, 1.0)
                per_chunk = BOUND_RATE // 10
                for offset in range(0, len(segment), per_chunk):
                    piece = segment[offset : offset + per_chunk]
                    await output.capture_frame(
                        rtc.AudioFrame(float_to_int16_bytes(piece), BOUND_RATE, 1, len(piece))
                    )
                    await asyncio.sleep(0.02)

                assert await wait_until(
                    lambda: len(scheduled) >= 3,
                    20,
                    "at least three schedules before the interrupt",
                )
                accepted = await bound_room.local_participant.perform_rpc(
                    destination_identity=AVATAR,
                    method=RPC_CLEAR_BUFFER,
                    payload="",
                    response_timeout=10.0,
                )
                assert accepted == "ok"
                assert await wait_until(
                    lambda: len(finished) == 1 and finished[0].interrupted is True,
                    20,
                    "interrupted playback_finished from the avatar",
                )
                scheduled_count = len(scheduled)
                await asyncio.sleep(0.6)
                assert len(scheduled) == scheduled_count
                # The generator may yield one frame across the interrupt;
                # the sender seals the interrupted segment (S2) and rejects
                # its schedule, so emitted can pass received by that frame.
                assert generator.stats["scheduled_frames"] >= scheduled_count
                assert 0 < finished[0].playback_position <= 1.0
                assert generator.stats["interrupts"] >= 1
            finally:
                if runner is not None:
                    await runner.aclose()
                if generator is not None:
                    await generator.aclose()
                for room in rooms:
                    if room.isconnected():
                        await room.disconnect()
                stop_server(process)

    asyncio.run(scenario())


def stop_server(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _server_command(binary: str, config_path: Path) -> tuple[list[str], dict[str, str]]:
    """Loopback-only server invocation for the throwaway local server.

    `--bind` restricts the signalling listener, `--node-ip` restricts the
    advertised IPv4 ICE candidates, and the IPv6 node IP env var restricts
    the advertised IPv6 candidates. Without these the server advertises a
    candidate per host interface address (LAN IPv4 addresses, ULA IPv6)
    and binds a UDP socket per candidate per transport, which exhausts
    the four-port range in `allocate_ports` once a host has more than one
    address: later participants get no `udp4` candidate and their connect
    times out in `wait_pc_connection`.
    """
    argv = [
        binary,
        "--bind",
        "127.0.0.1",
        "--node-ip",
        "127.0.0.1",
        "--config",
        str(config_path),
    ]
    env = {**os.environ, "LIVEKIT_RTC_NODE_IP_IPV6": "::1"}
    return argv, env


async def _start_server(binary: str, workdir: Path):
    """Starts the loopback server; returns (process, url, api_key, api_secret)."""
    ws_port, udp_first, udp_last, tcp_port = allocate_ports()
    api_key = f"test-{secrets.token_hex(8)}"
    api_secret = secrets.token_hex(32)
    config_path = workdir / "livekit.yaml"
    config_path.write_text(
        f"port: {ws_port}\n"
        "rtc:\n"
        f"  tcp_port: {tcp_port}\n"
        f"  port_range_start: {udp_first}\n"
        f"  port_range_end: {udp_last}\n"
        "  use_external_ip: false\n"
        "keys:\n"
        f"  {api_key}: {api_secret}\n",
        encoding="utf-8",
    )
    log_path = workdir / "livekit-server.log"
    argv, env = _server_command(binary, config_path)
    process = subprocess.Popen(
        argv,
        stdout=log_path.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                tail = log_path.read_text(encoding="utf-8")[-2000:]
                raise RuntimeError(f"livekit-server exited early:\n{tail}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{ws_port}/", timeout=1) as response:
                    if response.status == 200:
                        return process, f"ws://127.0.0.1:{ws_port}", api_key, api_secret
            except (urllib.error.URLError, OSError):
                await asyncio.sleep(0.2)
        raise RuntimeError("livekit-server did not become healthy within 20s")
    except BaseException:
        stop_server(process)
        raise
