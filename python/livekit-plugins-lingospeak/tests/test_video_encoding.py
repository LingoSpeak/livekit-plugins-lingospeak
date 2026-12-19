"""Unit tests for the environment-driven avatar video encoding.

Unset variables keep the standing publish behaviour (2.5 Mbps cap, the
configured video fps or 30, no degradation preference); set variables
override outright and invalid values raise instead of silently falling
back to the defaults.
"""

from __future__ import annotations

import pytest
from livekit import rtc

from livekit.plugins.lingospeak.avatar import (
    _video_codec_from_env,
    _video_degradation_preference_from_env,
    _video_encoding_from_env,
)

BITRATE_VAR = "LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE"
FRAMERATE_VAR = "LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE"
PREFERENCE_VAR = "LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE"
CODEC_VAR = "LINGOSPEAK_AVATAR_VIDEO_CODEC"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (BITRATE_VAR, FRAMERATE_VAR, PREFERENCE_VAR, CODEC_VAR):
        monkeypatch.delenv(name, raising=False)


def test_unset_defaults_match_standing_behaviour():
    encoding = _video_encoding_from_env(25.0)
    assert encoding.max_bitrate == 2_500_000
    assert encoding.max_framerate == 25.0
    assert _video_degradation_preference_from_env() is None
    assert _video_codec_from_env() is None


def test_unset_framerate_falls_back_to_30():
    assert _video_encoding_from_env(0.0).max_framerate == 30.0
    assert _video_encoding_from_env(60.0).max_framerate == 60.0


def test_bitrate_override(monkeypatch):
    monkeypatch.setenv(BITRATE_VAR, "1500000")
    encoding = _video_encoding_from_env(25.0)
    assert encoding.max_bitrate == 1_500_000
    assert encoding.max_framerate == 25.0


@pytest.mark.parametrize("raw", ["fast", "1.5", "0", "-100"])
def test_bitrate_invalid_raises(monkeypatch, raw):
    monkeypatch.setenv(BITRATE_VAR, raw)
    with pytest.raises(ValueError, match="LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE"):
        _video_encoding_from_env(25.0)


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_bitrate_nonfinite_raises(monkeypatch, raw):
    monkeypatch.setenv(BITRATE_VAR, raw)
    with pytest.raises(ValueError, match="LINGOSPEAK_AVATAR_VIDEO_MAX_BITRATE"):
        _video_encoding_from_env(25.0)


def test_framerate_override(monkeypatch):
    monkeypatch.setenv(FRAMERATE_VAR, "25")
    assert _video_encoding_from_env(60.0).max_framerate == 25.0


@pytest.mark.parametrize("raw", ["soon", "0", "-25"])
def test_framerate_invalid_raises(monkeypatch, raw):
    monkeypatch.setenv(FRAMERATE_VAR, raw)
    with pytest.raises(ValueError, match="LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE"):
        _video_encoding_from_env(25.0)


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_framerate_nonfinite_raises(monkeypatch, raw):
    monkeypatch.setenv(FRAMERATE_VAR, raw)
    with pytest.raises(ValueError, match="LINGOSPEAK_AVATAR_VIDEO_MAX_FRAMERATE"):
        _video_encoding_from_env(25.0)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("balanced", rtc.DegradationPreference.BALANCED),
        ("maintain-framerate", rtc.DegradationPreference.MAINTAIN_FRAMERATE),
        ("maintain-resolution", rtc.DegradationPreference.MAINTAIN_RESOLUTION),
        (
            "maintain-framerate-and-resolution",
            rtc.DegradationPreference.MAINTAIN_FRAMERATE_AND_RESOLUTION,
        ),
        ("MAINTAIN-RESOLUTION", rtc.DegradationPreference.MAINTAIN_RESOLUTION),
        (" maintain-resolution ", rtc.DegradationPreference.MAINTAIN_RESOLUTION),
    ],
)
def test_preference_names(monkeypatch, raw, expected):
    monkeypatch.setenv(PREFERENCE_VAR, raw)
    assert _video_degradation_preference_from_env() is expected


def test_preference_unknown_raises(monkeypatch):
    monkeypatch.setenv(PREFERENCE_VAR, "quality-first")
    with pytest.raises(
        ValueError, match="LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE"
    ):
        _video_degradation_preference_from_env()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("h264", rtc.VideoCodec.H264),
        ("vp8", rtc.VideoCodec.VP8),
        ("vp9", rtc.VideoCodec.VP9),
        ("av1", rtc.VideoCodec.AV1),
        ("VP9", rtc.VideoCodec.VP9),
        (" vp8 ", rtc.VideoCodec.VP8),
    ],
)
def test_codec_names(monkeypatch, raw, expected):
    monkeypatch.setenv(CODEC_VAR, raw)
    assert _video_codec_from_env() is expected


@pytest.mark.parametrize("raw", ["", "   "])
def test_codec_empty_is_unset(monkeypatch, raw):
    monkeypatch.setenv(CODEC_VAR, raw)
    assert _video_codec_from_env() is None


def test_codec_unknown_raises(monkeypatch):
    monkeypatch.setenv(CODEC_VAR, "h265")
    with pytest.raises(ValueError, match="LINGOSPEAK_AVATAR_VIDEO_CODEC"):
        _video_codec_from_env()
