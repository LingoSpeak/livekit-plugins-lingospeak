"""Served-by participant attributes published by AvatarWorker.

The quality gate reads the flat names `plugin_version`, `helper_sha256`
and `image_digest` back from the serving worker participant. These
tests pin that the worker publishes exactly those keys after joining
the room: the version from this package, the helper digest hashed
from the resolved helper binary at startup, and the image digest
only when the deployment supplied it through the environment —
absent env leaves the attribute unset, never an invented value.
"""

from __future__ import annotations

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


def _start_worker(monkeypatch, config) -> _RecordingParticipant:
    rooms: list[_ImmediateRoom] = []

    def _factory() -> _ImmediateRoom:
        room = _ImmediateRoom()
        rooms.append(room)
        return room

    monkeypatch.setattr(rtc, "Room", _factory)

    async def scenario() -> None:
        worker = AvatarWorker(config)
        try:
            await worker.start(
                url="wss://127.0.0.1:7880",
                token="worker-token",
                engine=FakeEngine(),
            )
            assert worker._started is True
        finally:
            await worker.aclose()

    asyncio.run(scenario())
    assert len(rooms) == 1
    return rooms[0].local_participant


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
