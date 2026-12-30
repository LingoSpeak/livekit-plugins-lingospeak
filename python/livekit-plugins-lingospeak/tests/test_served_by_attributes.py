"""Served-by participant attributes published by AvatarWorker.

The quality gate reads the flat names `plugin_version`, `helper_sha256`
and `image_digest` back from the serving worker participant. These
tests pin that the worker publishes exactly those keys during the
call, only after the first picture and first sound are out: the
version from this package, the helper digest from the `<helper>.sha256`
file prepared at image build (hashed only when that file is missing
or malformed), and the image digest only when the deployment supplied
it through the environment — absent env leaves the attribute unset,
never an invented value.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import types

import pytest
from livekit import rtc

from livekit.plugins.lingospeak import (
    IMAGE_DIGEST_ENV_VAR,
    AvatarWorker,
    LingospeakAvatarConfig,
    __version__,
)
from livekit.plugins.lingospeak import avatar as avatar_module
from test_unit import FakeEngine
from test_wire_contract import AVATAR, BOUND, FakeLocalParticipant, FakeRoom


def _config(tmp_path, monkeypatch, *, helper: bool = True) -> LingospeakAvatarConfig:
    helper_binary = None
    if helper:
        helper_binary = tmp_path / "lingospeak-avatar-helper"
        helper_binary.write_bytes(b"helper-bytes-for-served-by")
    monkeypatch.delenv("LINGOSPEAK_HELPER_BIN", raising=False)
    monkeypatch.delenv("LINGOSPEAK_HELPER_SHA256", raising=False)
    return LingospeakAvatarConfig(
        avatar_package="unused",
        sender_identity=BOUND,
        publish_audio=False,
        helper_binary=helper_binary,
    )


def test_attributes_carry_version_helper_digest_and_image_digest(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)
    image_digest = "sha256:" + "d" * 64
    monkeypatch.setenv(IMAGE_DIGEST_ENV_VAR, image_digest)

    attributes = avatar_module._served_by_attributes(config)

    assert attributes == {
        "plugin_version": __version__,
        "helper_sha256": hashlib.sha256(b"helper-bytes-for-served-by").hexdigest(),
        "image_digest": image_digest,
    }


def test_attributes_omit_image_digest_when_env_unset_or_blank(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)

    monkeypatch.delenv(IMAGE_DIGEST_ENV_VAR, raising=False)
    assert "image_digest" not in avatar_module._served_by_attributes(config)

    monkeypatch.setenv(IMAGE_DIGEST_ENV_VAR, "   ")
    assert "image_digest" not in avatar_module._served_by_attributes(config)


def test_attributes_omit_helper_digest_when_helper_unresolvable(
    tmp_path, monkeypatch
) -> None:
    missing = _config(tmp_path, monkeypatch, helper=False)
    missing.helper_binary = tmp_path / "no-such-helper"
    assert "helper_sha256" not in avatar_module._served_by_attributes(missing)

    unconfigured = _config(tmp_path, monkeypatch, helper=False)
    monkeypatch.setattr(avatar_module.shutil, "which", lambda _name: None)
    attributes = avatar_module._served_by_attributes(unconfigured)
    assert attributes == {"plugin_version": __version__}


class _RecordingParticipant(FakeLocalParticipant):
    def __init__(self, identity: str) -> None:
        super().__init__(identity)
        self.published_attributes: list[dict[str, str]] = []

    async def publish_track(self, track, options=None):
        return types.SimpleNamespace(sid="TR_servedby", track=track)

    async def set_attributes(self, attributes) -> None:
        self.published_attributes.append(dict(attributes))


class _ImmediateRoom(FakeRoom):
    def __init__(self) -> None:
        super().__init__()
        self.local_participant = _RecordingParticipant(AVATAR)

    async def connect(self, url, token) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False


class _HangingParticipant(_RecordingParticipant):
    async def set_attributes(self, attributes) -> None:
        await asyncio.Event().wait()


class _FailingParticipant(_RecordingParticipant):
    async def set_attributes(self, attributes) -> None:
        self.published_attributes.append(dict(attributes))
        raise RuntimeError("attribute publish failed")


def _run_worker(monkeypatch, config, participant_cls, *, await_publish: bool):
    rooms: list[_ImmediateRoom] = []

    def _factory() -> _ImmediateRoom:
        room = _ImmediateRoom()
        room.local_participant = participant_cls(AVATAR)
        rooms.append(room)
        return room

    monkeypatch.setattr(rtc, "Room", _factory)
    monkeypatch.setattr(avatar_module, "SERVED_BY_MEDIA_WAIT_S", 0.2)
    monkeypatch.setattr(avatar_module, "SERVED_BY_QUIET_WAIT_S", 0.2)
    outcome: dict[str, object] = {}

    async def scenario() -> None:
        worker = AvatarWorker(config)
        outcome["worker"] = worker
        try:
            await worker.start(
                url="wss://127.0.0.1:7880",
                token="worker-token",
                engine=FakeEngine(),
            )
            outcome["started_before_publish_done"] = worker._started is True and (
                worker._served_by_task is None or not worker._served_by_task.done()
            )
            if await_publish and worker._served_by_task is not None:
                await asyncio.wait_for(worker._served_by_task, timeout=10)
        finally:
            await asyncio.wait_for(worker.aclose(), timeout=10)

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))
    assert len(rooms) == 1
    return rooms[0].local_participant, outcome["worker"]


def _start_worker(monkeypatch, config) -> _RecordingParticipant:
    participant, _worker = _run_worker(
        monkeypatch, config, _RecordingParticipant, await_publish=True
    )
    return participant


def test_worker_start_publishes_served_by_attributes(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, monkeypatch)
    image_digest = "sha256:" + "e" * 64
    monkeypatch.setenv(IMAGE_DIGEST_ENV_VAR, image_digest)

    participant = _start_worker(monkeypatch, config)

    assert participant.published_attributes == [
        {
            "plugin_version": __version__,
            "helper_sha256": hashlib.sha256(b"helper-bytes-for-served-by").hexdigest(),
            "image_digest": image_digest,
        }
    ]


def _write_sidecar(helper_path, text: str) -> None:
    helper_path.with_name(helper_path.name + ".sha256").write_text(text)


def test_attributes_use_prepared_helper_digest_file_without_hashing(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)
    prepared = "f" * 64
    _write_sidecar(config.helper_binary, prepared + "\n")

    def _forbidden_hash(_path):
        raise AssertionError("helper must not be hashed when the .sha256 file is valid")

    monkeypatch.setattr(avatar_module, "_sha256_file", _forbidden_hash)

    attributes = avatar_module._served_by_attributes(config)

    assert attributes["helper_sha256"] == prepared


def test_attributes_accept_sha256sum_format_sidecar(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, monkeypatch)
    prepared = "a" * 64
    _write_sidecar(
        config.helper_binary, f"{prepared}  lingospeak-avatar-helper\n"
    )

    attributes = avatar_module._served_by_attributes(config)

    assert attributes["helper_sha256"] == prepared


def test_attributes_hash_helper_when_sidecar_missing_or_malformed(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)
    expected = hashlib.sha256(b"helper-bytes-for-served-by").hexdigest()

    # Missing sidecar: hash the helper.
    assert avatar_module._served_by_attributes(config)["helper_sha256"] == expected

    # Malformed sidecar: fall back to hashing, never use its content.
    _write_sidecar(config.helper_binary, "not-a-digest\n")
    assert avatar_module._served_by_attributes(config)["helper_sha256"] == expected


def test_attributes_ignore_helper_digest_environment(tmp_path, monkeypatch) -> None:
    # A helper digest is never read from the environment, even when a
    # name carrying one is set.
    config = _config(tmp_path, monkeypatch)
    monkeypatch.setenv("LINGOSPEAK_HELPER_SHA256", "b" * 64)

    attributes = avatar_module._served_by_attributes(config)

    assert attributes["helper_sha256"] == hashlib.sha256(
        b"helper-bytes-for-served-by"
    ).hexdigest()


def test_attributes_with_deployment_env_use_digest_file(
    tmp_path, monkeypatch
) -> None:
    # A deployment environment for a worker: LINGOSPEAK_HELPER_BIN +
    # image digest, and no helper-digest env name. The digest comes
    # from the sidecar.
    helper_binary = tmp_path / "lingospeak-avatar-helper"
    helper_binary.write_bytes(b"helper-bytes-for-served-by")
    prepared = "c" * 64
    _write_sidecar(helper_binary, prepared + "\n")
    monkeypatch.setenv("LINGOSPEAK_HELPER_BIN", str(helper_binary))
    monkeypatch.setenv(IMAGE_DIGEST_ENV_VAR, "sha256:" + "d" * 64)

    def _forbidden_hash(_path):
        raise AssertionError("helper must not be hashed")

    monkeypatch.setattr(avatar_module, "_sha256_file", _forbidden_hash)
    config = _config(tmp_path, monkeypatch, helper=False)
    monkeypatch.setenv("LINGOSPEAK_HELPER_BIN", str(helper_binary))
    monkeypatch.setenv(IMAGE_DIGEST_ENV_VAR, "sha256:" + "d" * 64)

    attributes = avatar_module._served_by_attributes(config)

    assert attributes["helper_sha256"] == prepared
    assert attributes["image_digest"] == "sha256:" + "d" * 64


def test_hanging_publish_does_not_block_or_fail_start(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, monkeypatch)

    participant, worker = _run_worker(
        monkeypatch, config, _HangingParticipant, await_publish=False
    )

    # start() returned while the publish was still pending, and aclose()
    # ended the background task cleanly instead of waiting on it.
    assert worker._served_by_task is None
    assert participant.published_attributes == []


def test_failing_publish_does_not_fail_start_or_close(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, monkeypatch)

    participant, worker = _run_worker(
        monkeypatch, config, _FailingParticipant, await_publish=True
    )

    assert worker._served_by_task is None
    # The attempt was made (and recorded by the fake) before it raised;
    # start() and aclose() above completed regardless.
    assert len(participant.published_attributes) == 1


def test_no_helper_access_before_first_picture_and_sound(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)
    monkeypatch.setattr(avatar_module, "SERVED_BY_MEDIA_WAIT_S", 3.0)
    monkeypatch.setattr(avatar_module, "SERVED_BY_QUIET_WAIT_S", 3.0)
    seen: dict[str, object] = {"calls": 0}
    holder: dict[str, object] = {}

    real_attributes = avatar_module._served_by_attributes

    def _recording_attributes(cfg):
        seen["calls"] = int(seen["calls"]) + 1
        runner = holder["worker"]._runner
        seen["video_out"] = runner._first_video_pushed.is_set()
        seen["audio_out"] = runner._first_audio_pushed.is_set()
        return real_attributes(cfg)

    monkeypatch.setattr(avatar_module, "_served_by_attributes", _recording_attributes)

    rooms: list[_ImmediateRoom] = []

    def _factory() -> _ImmediateRoom:
        room = _ImmediateRoom()
        rooms.append(room)
        return room

    monkeypatch.setattr(rtc, "Room", _factory)

    async def scenario() -> None:
        worker = AvatarWorker(config)
        holder["worker"] = worker
        try:
            await worker.start(
                url="wss://127.0.0.1:7880",
                token="worker-token",
                engine=FakeEngine(),
            )
            # start() returned with no served-by file access at all:
            # the background task is still waiting for the first media.
            seen["calls_after_start"] = seen["calls"]
            await worker.push_pcm(array.array("f", [0.1] * 16000), 16000)
            await worker.flush_segment()
            assert worker._served_by_task is not None
            await asyncio.wait_for(worker._served_by_task, timeout=10)
        finally:
            await asyncio.wait_for(worker.aclose(), timeout=10)

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))

    assert seen["calls_after_start"] == 0
    assert seen["calls"] == 1
    assert seen["video_out"] is True
    assert seen["audio_out"] is True
    assert len(rooms[0].local_participant.published_attributes) == 1


def test_worker_start_without_image_env_leaves_attribute_unset(
    tmp_path, monkeypatch
) -> None:
    config = _config(tmp_path, monkeypatch)
    monkeypatch.delenv(IMAGE_DIGEST_ENV_VAR, raising=False)

    participant = _start_worker(monkeypatch, config)

    assert len(participant.published_attributes) == 1
    published = participant.published_attributes[0]
    assert published["plugin_version"] == __version__
    assert published["helper_sha256"] == hashlib.sha256(
        b"helper-bytes-for-served-by"
    ).hexdigest()
    assert "image_digest" not in published
