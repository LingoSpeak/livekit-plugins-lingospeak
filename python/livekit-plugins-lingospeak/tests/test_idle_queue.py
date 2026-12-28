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
        # Handed-out number -> idle or not, for gap accounting.
        self.kinds: dict[int, bool] = {}

    def _frame(self, *, speech, idle, ends=False):
        number = self._handed
        self._handed += 1
        self.kinds[number] = idle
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


def _assert_gaps_are_stand_ins_only(shown, kinds):
    """Every handed-out number missing from `shown` must be an idle
    stand-in directly followed by a speech picture.

    A missing speech picture, or a stand-in followed by anything else,
    is a picture the film moved on to that was never presented.
    """
    assert shown == sorted(shown) and len(set(shown)) == len(shown)
    for a, b in zip(shown, shown[1:]):
        for missing in range(a + 1, b):
            assert kinds.get(missing), f"speech picture {missing} never shown"
            assert kinds.get(missing + 1) is False, (
                f"stand-in {missing} not directly followed by a speech picture"
            )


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
        return engine.reply_pictures, engine.kinds, shown, starts

    reply_pictures, kinds, shown, starts = asyncio.run(run())
    for start in starts:
        ahead = next(i for i, number in enumerate(shown[start:]) if number in reply_pictures)
        # Three held, one more for the picture already on its way out.
        assert ahead <= 4, f"{ahead} idle pictures before the reply"
    # Every reply picture the film moved on to is shown, once and in
    # order. The only handed-out numbers that may be missing are idle
    # stand-ins directly followed by a speech picture: a poke that runs
    # before the next feed lands hands out the rest picture between
    # speech pictures, and presenting that rest flash mid-reply (or
    # holding the sound for it) is the fault this guards against. The
    # slice starts at the first reply, after the warmup hand-out that
    # presentation never queues.
    _assert_gaps_are_stand_ins_only(shown[starts[0] :], kinds)


class InterleavedIdleEngine(BatchEngine):
    """Hands out a rest stand-in between two speech pictures in one poke.

    The real poke races the producer's next feed on the single engine
    executor: whichever lands first decides whether the batch starts
    with speech or with the idle fallback. Scripting the interleave
    makes that race deterministic on every interpreter: the first poke
    that finds at least three fed chunks drawable returns the scripted
    batch, and the test asserts that this actually happened.
    """

    def __init__(self):
        super().__init__()
        self.scripted_before: int | None = None
        self.scripted_stand_in: int | None = None
        self.scripted_after: int | None = None

    def pump_frames(self, presented=None):
        if self.scripted_stand_in is None and self._audio >= 3:
            batch = [
                self._frame(speech=True, idle=False),
                self._frame(speech=False, idle=True),
                self._frame(speech=True, idle=False),
                self._frame(speech=True, idle=False),
            ]
            numbers = [int.from_bytes(frame.bgra[:4], "little") for frame in batch]
            self.scripted_before, self.scripted_stand_in, self.scripted_after = (
                numbers[0],
                numbers[1],
                numbers[2],
            )
            self._audio -= 3
            return batch
        return super().pump_frames(presented)


def test_an_idle_stand_in_ahead_of_queued_speech_takes_no_slot():
    async def run():
        engine = InterleavedIdleEngine()
        config = LingospeakAvatarConfig(avatar_package="unused", fps=25.0, width=SIZE, height=SIZE)
        gen = LingospeakVideoGenerator(config, engine=engine)
        shown = []
        # Stats snapshot spanning only the scripted stand-in's slot:
        # taken when the speech picture before it is shown, checked
        # when the speech picture after it is shown.
        window: dict[str, int] = {}

        async def consume():
            async for item in gen:
                if isinstance(item, rtc.VideoFrame) and hasattr(item, "_lingospeak_serial"):
                    number = int.from_bytes(bytes(item.data[:4]), "little")
                    shown.append(number)
                    if number == engine.scripted_before:
                        window["held_before"] = gen.stats["held_sound_frames"]
                        window["late_before"] = gen.stats["late_pictures_dropped"]
                    elif number == engine.scripted_after and "held_before" in window:
                        window["held_at_after"] = gen.stats["held_sound_frames"]
                        window["late_at_after"] = gen.stats["late_pictures_dropped"]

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
        return engine, shown, window

    engine, shown, window = asyncio.run(run())
    # The scripted case must actually have fired, or this test proves
    # nothing about it.
    assert engine.scripted_stand_in is not None
    assert engine.scripted_before in shown
    assert engine.scripted_after in shown
    assert engine.scripted_stand_in not in shown
    # No sound ran ahead for the stand-in: within its slot nothing was
    # held and nothing was dropped. (A global zero would also fail for
    # a genuine late picture elsewhere in the run under load.)
    assert window["held_at_after"] == window["held_before"]
    assert window["late_at_after"] == window["late_before"]
    # And no other handed-out picture went missing unexplained.
    first_reply = next(i for i, n in enumerate(shown) if n in engine.reply_pictures)
    _assert_gaps_are_stand_ins_only(shown[first_reply:], engine.kinds)
