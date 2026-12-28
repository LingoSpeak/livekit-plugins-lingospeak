"""Tests for the dev-only, off-by-default P1 frame tap (`_frame_tap.py`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.plugins.lingospeak._frame_tap import (
    FRAME_TAP_ENV_VAR,
    FRAME_TAP_MAX_BYTES_ENV_VAR,
    iter_tap_records,
)

from test_unit import FakeEngine, collect_until_segment_end, tone_frames


def make_tapped_generator(fake: FakeEngine, **kwargs) -> LingospeakVideoGenerator:
    config = LingospeakAvatarConfig(avatar_package="unused", fps=1000.0)
    return LingospeakVideoGenerator(config, engine=fake, **kwargs)


async def run_one_segment(gen: LingospeakVideoGenerator) -> tuple[list, list]:
    for frame in tone_frames(24000, 1.0):
        await gen.push_audio(frame)
    await gen.push_audio(AudioSegmentEnd(interrupted=False))
    items = await collect_until_segment_end(gen.__aiter__())
    videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
    audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
    return videos, audios


def test_tap_is_off_by_default_and_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(FRAME_TAP_ENV_VAR, raising=False)

    async def scenario() -> None:
        gen = make_tapped_generator(FakeEngine())
        try:
            assert gen._tap is None
            assert gen.frame_tap_dir is None
            videos, audios = await run_one_segment(gen)
            assert len(videos) == 25
            assert len(audios) == 25
        finally:
            await gen.aclose()

    asyncio.run(scenario())
    assert not tmp_path.exists() or list(tmp_path.iterdir()) == []


def test_explicit_empty_dir_forces_off_even_when_env_set(tmp_path, monkeypatch):
    monkeypatch.setenv(FRAME_TAP_ENV_VAR, str(tmp_path))
    gen = make_tapped_generator(FakeEngine(), frame_tap_dir="")
    try:
        assert gen.frame_tap_dir is None
    finally:
        asyncio.run(gen.aclose())
    assert list(tmp_path.iterdir()) == []


def test_env_flag_taps_every_published_frame_losslessly(tmp_path, monkeypatch):
    monkeypatch.setenv(FRAME_TAP_ENV_VAR, str(tmp_path))

    async def scenario() -> tuple[Path, list[rtc.VideoFrame], list[rtc.AudioFrame]]:
        gen = make_tapped_generator(FakeEngine())
        try:
            assert gen.frame_tap_dir is not None
            videos, audios = await run_one_segment(gen)
            tap_dir = gen.frame_tap_dir
            return tap_dir, videos, audios
        finally:
            await gen.aclose()

    tap_dir, videos, audios = asyncio.run(scenario())
    records = list(iter_tap_records(tap_dir))
    tapped_videos = [r for r in records if r["kind"] == "video"]
    tapped_audios = [r for r in records if r["kind"] == "audio"]

    assert len(tapped_videos) == len(videos)
    assert len(tapped_audios) == len(audios)
    assert [r["seq"] for r in tapped_videos] == list(range(len(videos)))
    assert [r["seq"] for r in tapped_audios] == list(range(len(audios)))

    for record, frame in zip(tapped_videos, videos, strict=True):
        assert record["width"] == frame.width
        assert record["height"] == frame.height
        assert record["format"] == "I420"
        assert len(record["payload"]) == frame.width * frame.height * 3 // 2
        assert hashlib.sha256(record["payload"]).hexdigest() == record["sha256"]
        converted = frame.convert(rtc.VideoBufferType.I420)
        assert record["payload"] == bytes(converted.data)
    for record, frame in zip(tapped_audios, audios, strict=True):
        assert record["sample_rate"] == frame.sample_rate == 48000
        assert record["payload"] == bytes(frame.data)
        assert hashlib.sha256(record["payload"]).hexdigest() == record["sha256"]

    monos = [r["mono_s"] for r in records]
    walls = [r["wall_s"] for r in records]
    assert monos == sorted(monos)
    assert walls == sorted(walls)
    assert all(r["t_rel_s"] >= 0 for r in records)
    assert tap_dir.parent == tmp_path

    manifest = json.loads((tap_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["video_frames"] == len(videos)
    assert manifest["audio_frames"] == len(audios)
    assert manifest["capped"] is False
    assert manifest["dropped_queue"] == 0
    assert manifest["bytes_written"] > 0


def test_hard_cap_stops_cleanly_without_partial_records(tmp_path, monkeypatch):
    monkeypatch.setenv(FRAME_TAP_ENV_VAR, str(tmp_path))
    monkeypatch.setenv(FRAME_TAP_MAX_BYTES_ENV_VAR, "20000")

    async def scenario() -> tuple[Path, int, int]:
        gen = make_tapped_generator(FakeEngine())
        try:
            videos, audios = await run_one_segment(gen)
            return gen.frame_tap_dir, len(videos), len(audios)
        finally:
            await gen.aclose()

    tap_dir, n_videos, n_audios = asyncio.run(scenario())
    manifest = json.loads((tap_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["capped"] is True
    total = sum(
        (tap_dir / name).stat().st_size for name in ("video.bin", "audio.pcm", "index.jsonl")
    )
    assert total <= 20000
    records = list(iter_tap_records(tap_dir))  # raises if a record is partial/corrupt
    assert 0 < len(records) < n_videos + n_audios
    for kind in ("video", "audio"):
        seqs = [r["seq"] for r in records if r["kind"] == kind]
        assert seqs == list(range(len(seqs)))
