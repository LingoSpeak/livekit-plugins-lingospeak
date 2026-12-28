"""Between replies the generator keeps only a few pictures ahead, so the next
reply's first picture is not held back behind a queue of idle ones.

The fake engine mirrors the helper's poke batch: up to four reply pictures
while it holds audio, one idle-fallback picture otherwise. Every picture
carries its handout number in its pixels.
"""

import asyncio
import math
from array import array

from livekit import rtc
from livekit.plugins.lingospeak._engine import EngineFrame
from livekit.plugins.lingospeak.avatar import (
    LingospeakAvatarConfig,
    LingospeakVideoGenerator,
)

SIZE = 8
RATE = 24000
CHUNK = RATE * 40 // 1000


class BatchEngine:
    def __init__(self):
        self.helper_version = "0.2.42"
        self.broken = False
        self._audio = 0
        self._flushed = False
        self._handed = 0
        self.reply_pictures = set()

    def _frame(self, *, speech, idle, ends=False):
        number = self._handed
        self._handed += 1
        if not idle:
            self.reply_pictures.add(number)
        return EngineFrame(
            bgra=number.to_bytes(4, "little") * (SIZE * SIZE),
            width=SIZE,
            height=SIZE,
            audio_rate=RATE,
            audio=array("f", [0.1] * CHUNK),
            is_speech=speech,
            ends_reply=ends,
            idle=idle,
        )

    def feed(self, samples, sample_rate):
        self._audio += max(1, len(samples) // CHUNK)

    def flush_tail(self):
        self._flushed = True

    def pump_frames(self, presented=None):
        frames = []
        while self._audio and len(frames) < 4:
            self._audio -= 1
            ends = self._flushed and not self._audio
            frames.append(self._frame(speech=True, idle=False, ends=ends))
            if ends:
                self._flushed = False
        return frames or [self._frame(speech=False, idle=True)]

    def idle_frame(self, presented=None):
        return self._frame(speech=False, idle=True)

    def interrupt(self, presented=None):
        self._audio = 0

    def set_state(self, code):
        pass

    def close(self):
        pass


def test_next_reply_starts_behind_at_most_three_idle_pictures():
    async def run():
        engine = BatchEngine()
        config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=SIZE, height=SIZE)
        gen = LingospeakVideoGenerator(config, engine=engine)
        shown = []

        async def consume():
            async for item in gen:
                if isinstance(item, rtc.VideoFrame) and hasattr(item, "_lingospeak_serial"):
                    shown.append(int.from_bytes(bytes(item.data[:4]), "little"))

        consumer = asyncio.create_task(consume())
        samples = array("f", (0.3 * math.sin(i / 10) for i in range(RATE * 3 // 2)))
        starts = []
        try:
            for _ in range(2):
                await asyncio.sleep(0.6)
                starts.append(len(shown))
                await gen.push_pcm(samples, RATE)
                await gen.flush_segment()
                await asyncio.sleep(2.2)
        finally:
            await gen.aclose()
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        return engine.reply_pictures, shown, starts

    reply_pictures, shown, starts = asyncio.run(run())
    for start in starts:
        ahead = next(i for i, number in enumerate(shown[start:]) if number in reply_pictures)
        # Three held, one more for the picture already on its way out.
        assert ahead <= 4, f"{ahead} idle pictures before the reply"
    # Every reply picture the film moved on to is shown, once and in
    # order. Idle stand-ins are not film motion: a poke that runs before
    # the next feed lands hands out the rest picture between speech
    # pictures, and presenting that rest flash mid-reply (or holding the
    # sound for it) is the fault this guards against, so continuity is
    # asserted over reply pictures only.
    later = [number for number in shown if number in reply_pictures]
    assert later == [n for n in sorted(reply_pictures) if n <= later[-1]]


class InterleavedIdleEngine(BatchEngine):
    """Hands out a rest stand-in between two speech pictures in one poke.

    The real poke races the producer's next feed on the single engine
    executor: whichever lands first decides whether the batch starts
    with speech or with the idle fallback. Scripting the interleave
    makes that race deterministic on every interpreter.
    """

    def __init__(self):
        super().__init__()
        self._scripted = False

    def pump_frames(self, presented=None):
        if not self._scripted and self._audio >= 4:
            self._scripted = True
            self._audio -= 3
            return [
                self._frame(speech=True, idle=False),
                self._frame(speech=False, idle=True),
                self._frame(speech=True, idle=False),
                self._frame(speech=True, idle=False),
            ]
        return super().pump_frames(presented)


def test_an_idle_stand_in_ahead_of_queued_speech_takes_no_slot():
    async def run():
        engine = InterleavedIdleEngine()
        config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=SIZE, height=SIZE)
        gen = LingospeakVideoGenerator(config, engine=engine)
        shown = []

        async def consume():
            async for item in gen:
                if isinstance(item, rtc.VideoFrame) and hasattr(item, "_lingospeak_serial"):
                    shown.append(int.from_bytes(bytes(item.data[:4]), "little"))

        consumer = asyncio.create_task(consume())
        samples = array("f", (0.3 * math.sin(i / 10) for i in range(RATE * 3 // 2)))
        try:
            await asyncio.sleep(0.6)
            await gen.push_pcm(samples, RATE)
            await gen.flush_segment()
            await asyncio.sleep(2.2)
        finally:
            await gen.aclose()
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        return engine.reply_pictures, shown, dict(gen.stats)

    reply_pictures, shown, stats = asyncio.run(run())
    later = [number for number in shown if number in reply_pictures]
    assert later == [n for n in sorted(reply_pictures) if n <= later[-1]]
    # No sound ran ahead for the stand-in: nothing held, nothing dropped.
    assert stats["held_sound_frames"] == 0
    assert stats["late_pictures_dropped"] == 0
