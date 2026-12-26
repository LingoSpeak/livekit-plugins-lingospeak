"""A cover repeat is always the picture sent last, never an older one.

Every picture this engine hands out carries its film position, which only
moves forward. The real runner forwards the generator into a recording
synchronizer, so `note_presented_frame` is driven as in a live session.
A position that goes back means the plugin sent an old picture again
among newer ones.
"""

from __future__ import annotations

import asyncio
import struct
import time
from array import array

import pytest
from livekit import rtc

from livekit.plugins.lingospeak._engine import EngineFrame
from test_presentation_delay import (
    _CapturingSynchronizer,
    _presented_runner,
    _wait_until,
)
from test_unit import FakeEngine, make_generator, tone_frames


class FilmEngine(FakeEngine):
    """Pictures encode an ever-advancing film position."""

    def __init__(self, *, draw_seconds: float, closing: int) -> None:
        super().__init__()
        self.helper_version = "0.2.19"
        self.draw_seconds = draw_seconds
        self.closing = closing
        self._closing_due = 0
        self.position = 0
        self.speech_positions: set[int] = set()

    def _picture(self, **fields) -> EngineFrame:
        self.position += 1
        return EngineFrame(
            bgra=struct.pack("<I", self.position) * 4,
            width=2,
            height=2,
            audio_rate=fields.pop("audio_rate", 16000),
            audio=fields.pop("audio", array("f", [0.0] * 640)),
            **fields,
        )

    def _frame(self, piece: array, *, ends: bool) -> EngineFrame:
        frame = self._picture(
            audio_rate=self.rate,
            audio=array("f", piece),
            is_speech=True,
            ends_reply=ends,
        )
        self.speech_positions.add(self.position)
        return frame

    def interrupt(self, presented=None) -> None:
        super().interrupt(presented)
        self._closing_due = self.closing

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        time.sleep(self.draw_seconds)
        # Closing pictures are drawn when pumped, like every other picture.
        due, self._closing_due = self._closing_due, 0
        if due:
            return [
                self._picture(is_speech=False, ends_reply=step == due - 1)
                for step in range(due)
            ]
        return super().pump_frames(presented)

    def idle_frame(self, presented=None) -> EngineFrame:
        time.sleep(self.draw_seconds)
        return self._picture(idle=True)


def _positions(frames) -> list[int]:
    return [
        struct.unpack_from("<I", bytes(frame.data))[0]
        for frame in frames
        if isinstance(frame, rtc.VideoFrame)
    ]


# Speech pictures of a 30-picture reply sent before the stop: before the
# first one, start, middle, end.
@pytest.mark.parametrize("stop_after", [0, 1, 12, 29])
# Slow draws outlast a frame period, so paced cover repeats fill the wait.
@pytest.mark.parametrize("draw_seconds", [0.0, 0.1])
# (closing pictures per stop, pictures sent between the two stops of a double
# interruption or None for a single stop).
@pytest.mark.parametrize(
    "closing,second_stop", [(0, None), (0, 0), (0, 2), (5, None)]
)
def test_sent_film_position_never_goes_back(
    stop_after: int, draw_seconds: float, closing: int, second_stop: int | None
) -> None:
    async def scenario() -> None:
        engine = FilmEngine(draw_seconds=draw_seconds, closing=closing)
        gen = make_generator(engine, fps=100.0)
        sync = _CapturingSynchronizer()
        runner = _presented_runner(gen, sync)
        forward = asyncio.create_task(runner._forward_video())
        producers = []

        def sent() -> list[int]:
            return _positions(sync.pushed)

        def speech_sent() -> int:
            return sum(p in engine.speech_positions for p in sent())

        async def more_pictures(count: int) -> None:
            target = len(sent()) + count
            await _wait_until(lambda: len(sent()) >= target)

        async def reply() -> None:
            for frame in tone_frames(24000, 1.2):
                await gen.push_audio(frame)
            await gen.flush_segment()

        try:
            await more_pictures(3)
            # Two replies in a row, each stopped, with rest between them.
            for _ in range(2):
                before = speech_sent()
                producers.append(asyncio.create_task(reply()))
                await _wait_until(lambda: speech_sent() >= before + stop_after)
                producers[-1].cancel()
                runner._on_clear_buffer()
                if second_stop is not None:
                    await more_pictures(second_stop)
                    runner._on_clear_buffer()
                await more_pictures(12)
        finally:
            for task in [forward, *producers]:
                task.cancel()
            await asyncio.gather(forward, *producers, return_exceptions=True)
            await gen.aclose()

        positions = sent()
        back = [
            (index, positions[index - 3 : index + 3])
            for index in range(1, len(positions))
            if positions[index] < positions[index - 1]
        ]
        assert not back, f"film went back at (sent index, positions around): {back}"

    asyncio.run(scenario())
