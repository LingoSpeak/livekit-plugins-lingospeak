"""Tests for the opt-in non-TLS ICE server connect option.

The filter keeps STUN and TURN over UDP or TCP from a server's advertised
ICE list and drops every TLS TURN (`turns:`) URL. The default config
connects with no RTC options at all, so customer deployments are
unchanged.
"""

from __future__ import annotations

import asyncio

import pytest
from livekit import rtc

from livekit.plugins.lingospeak import (
    LingospeakAvatarConfig,
    filter_non_tls_ice_servers,
    non_tls_rtc_config,
)
from livekit.plugins.lingospeak.avatar import (
    _connect_worker_room,
    _room_connect_options,
)


def _server_list() -> list[rtc.IceServer]:
    return [
        rtc.IceServer(urls=["stun:turn.example.test:3478"]),
        rtc.IceServer(
            urls=["turn:turn.example.test:3478?transport=udp"],
            username="participant-user",
            password="participant-pass",
        ),
        rtc.IceServer(
            urls=["turn:turn.example.test:3478?transport=tcp"],
            username="participant-user",
            password="participant-pass",
        ),
        rtc.IceServer(
            urls=["turns:turn.example.test:5349?transport=tcp"],
            username="participant-user",
            password="participant-pass",
        ),
    ]


def test_filter_drops_turns_urls_and_keeps_stun_and_turn() -> None:
    filtered = filter_non_tls_ice_servers(_server_list())

    assert [list(server.urls) for server in filtered] == [
        ["stun:turn.example.test:3478"],
        ["turn:turn.example.test:3478?transport=udp"],
        ["turn:turn.example.test:3478?transport=tcp"],
    ]
    assert filtered[1].username == "participant-user"
    assert filtered[1].password == "participant-pass"


def test_filter_keeps_non_tls_urls_of_a_mixed_server() -> None:
    servers = [
        rtc.IceServer(
            urls=[
                "turns:turn.example.test:5349?transport=tcp",
                "turn:turn.example.test:3478?transport=tcp",
            ],
            username="participant-user",
            password="participant-pass",
        )
    ]

    filtered = filter_non_tls_ice_servers(servers)

    assert [list(server.urls) for server in filtered] == [
        ["turn:turn.example.test:3478?transport=tcp"]
    ]
    assert filtered[0].username == "participant-user"


def test_filter_does_not_mutate_the_input_servers() -> None:
    servers = _server_list()
    before = [list(server.urls) for server in servers]

    filter_non_tls_ice_servers(servers)

    assert [list(server.urls) for server in servers] == before


def test_non_tls_rtc_config_carries_only_the_filtered_servers() -> None:
    config = non_tls_rtc_config(_server_list())

    assert [url for server in config.ice_servers for url in server.urls] == [
        "stun:turn.example.test:3478",
        "turn:turn.example.test:3478?transport=udp",
        "turn:turn.example.test:3478?transport=tcp",
    ]


def test_non_tls_rtc_config_all_tls_input_fails() -> None:
    with pytest.raises(ValueError, match="no non-TLS ICE servers"):
        non_tls_rtc_config(
            [
                rtc.IceServer(
                    urls=["turns:turn.example.test:5349?transport=tcp"],
                    username="participant-user",
                    password="participant-pass",
                )
            ]
        )


def test_non_tls_rtc_config_empty_input_fails() -> None:
    with pytest.raises(ValueError, match="no non-TLS ICE servers"):
        non_tls_rtc_config([])


def test_default_config_connects_with_no_room_options() -> None:
    config = LingospeakAvatarConfig()

    assert config.exclude_tls_turn_servers is False
    assert config.ice_servers is None
    assert _room_connect_options(config) is None


def test_opt_in_without_ice_servers_fails() -> None:
    config = LingospeakAvatarConfig(exclude_tls_turn_servers=True)

    with pytest.raises(ValueError, match="requires ice_servers"):
        _room_connect_options(config)


def test_opt_in_with_only_tls_servers_fails() -> None:
    config = LingospeakAvatarConfig(
        exclude_tls_turn_servers=True,
        ice_servers=[
            rtc.IceServer(
                urls=["turns:turn.example.test:5349?transport=tcp"],
                username="participant-user",
                password="participant-pass",
            )
        ],
    )

    with pytest.raises(ValueError, match="no non-TLS ICE servers"):
        _room_connect_options(config)


class _StrictRoom:
    """Accepts only (url, token), like the existing start() test fakes."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def connect(self, url, token) -> None:
        self.calls.append((url, token))


class _RecordingRoom:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def connect(self, url, token, options=None) -> None:
        self.calls.append((url, token, options))


def test_default_connect_passes_no_options() -> None:
    room = _StrictRoom()

    async def scenario() -> None:
        await _connect_worker_room(
            room, "wss://example.test", "token", LingospeakAvatarConfig()
        )

    asyncio.run(scenario())
    assert room.calls == [("wss://example.test", "token")]


def test_opt_in_connect_passes_filtered_rtc_config() -> None:
    room = _RecordingRoom()
    config = LingospeakAvatarConfig(
        exclude_tls_turn_servers=True,
        ice_servers=_server_list(),
    )

    async def scenario() -> None:
        await _connect_worker_room(room, "wss://example.test", "token", config)

    asyncio.run(scenario())
    assert len(room.calls) == 1
    url, token, options = room.calls[0]
    assert (url, token) == ("wss://example.test", "token")
    assert options is not None
    assert [u for s in options.rtc_config.ice_servers for u in s.urls] == [
        "stun:turn.example.test:3478",
        "turn:turn.example.test:3478?transport=udp",
        "turn:turn.example.test:3478?transport=tcp",
    ]
