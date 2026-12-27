"""A reply must not wait behind a long queue of idle pictures."""

import asyncio

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd
from livekit.plugins.lingospeak.avatar import (
    IDLE_FRAMES_AHEAD_ENV_VAR,
    LingospeakAvatarConfig,
    LingospeakVideoGenerator,
)

from test_transition_stall import HEIGHT, RATE, WIDTH, SlowTransitionEngine, _tone


class BatchingEngine(SlowTransitionEngine):
    """Like the helper, one poke at rest draws several idle pictures, so the
    generator's top-up can hold a queue of them."""

    def pump_frames(self, presented=None):
        frames = super().pump_frames(presented)
        if frames and frames[0].idle:
            return frames * 2
        return frames


def _config(**extra):
    return LingospeakAvatarConfig(
        avatar_package="unused", fps=25.0, width=WIDTH, height=HEIGHT, **extra
    )


async def _pictures_before_the_second_reply(config):
    """Pictures presented between a reply's arrival at rest and its first."""
    gen = LingospeakVideoGenerator(config, engine=BatchingEngine())
    tags: list[int] = []

    async def consume():
        async for item in gen:
            if isinstance(item, rtc.VideoFrame):
                tags.append(item.data[0])

    async def reply():
        samples = _tone(0.6)
        pcm = b"".join(int(v * 32767).to_bytes(2, "little", signed=True) for v in samples)
        await gen.push_audio(rtc.AudioFrame(pcm, RATE, 1, len(samples)))
        await gen.push_audio(AudioSegmentEnd())

    def speaking(tag):
        return 10 <= tag < 200

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.sleep(0.3)
        await reply()
        await asyncio.sleep(3.5)  # the first reply ends; the picture rests
        assert any(map(speaking, tags)) and not speaking(tags[-1])
        arrived = len(tags)
        await reply()
        await asyncio.sleep(2.0)
        return next(i for i, tag in enumerate(tags[arrived:]) if speaking(tag))
    finally:
        await gen.aclose()
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


def test_a_reply_at_rest_starts_within_ten_pictures(monkeypatch):
    monkeypatch.delenv(IDLE_FRAMES_AHEAD_ENV_VAR, raising=False)
    assert asyncio.run(_pictures_before_the_second_reply(_config())) <= 10


def test_the_setting_comes_from_config_then_environment(monkeypatch):
    def ahead(config):
        return LingospeakVideoGenerator(config, engine=SlowTransitionEngine())

    monkeypatch.setenv(IDLE_FRAMES_AHEAD_ENV_VAR, "3")
    assert ahead(_config())._idle_frames_ahead == 3
    assert ahead(_config(idle_frames_ahead=25))._idle_frames_ahead == 25
    for bad in ("2", "26", "many"):
        monkeypatch.setenv(IDLE_FRAMES_AHEAD_ENV_VAR, bad)
        with pytest.raises(ValueError, match=IDLE_FRAMES_AHEAD_ENV_VAR):
            ahead(_config())
