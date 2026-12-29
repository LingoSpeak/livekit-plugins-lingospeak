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
import threading
import time
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak._engine import EngineFrame
from test_presentation_delay import (
    _CapturingSynchronizer,
    _presented_runner,
    _wait_until,
)
from test_unit import FakeEngine, aclose_quietly, make_generator, tone_frames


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
                self._picture(is_speech=False, ends_reply=step == due - 1) for step in range(due)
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


class _YieldRecorder:
    """Records every video frame the generator yields, with the
    presented/yielded serials the generator had at that moment."""

    def __init__(self, gen, records: list[str]) -> None:
        self._gen = gen
        self._records = records
        self._iter = gen.__aiter__()

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._iter.__anext__()
        if isinstance(item, rtc.VideoFrame):
            tag = item.data[0] if item.data else -1
            serial = getattr(item, "_lingospeak_serial", None)
            queue_tags = ",".join(
                str(frame.bgra[0] if frame.bgra else -1) for frame in list(self._gen._queue)[:4]
            )
            behind = self._gen._behind[1] if self._gen._behind else None
            behind_tag = behind.bgra[0] if behind is not None and behind.bgra else -1
            self._records.append(
                f"{tag}/s{serial}/p{self._gen._last_presented_serial}"
                f"/y{self._gen._last_yielded_serial}/e{self._gen._last_yielded_epoch}"
                f"!{self._gen._epoch}/q[{queue_tags}]/b{behind_tag}"
            )
        elif isinstance(item, AudioSegmentEnd):
            self._records.append(f"END({item.interrupted})")
        return item

    def __getattr__(self, name):
        return getattr(self._gen, name)


class _SlowPushSynchronizer(_CapturingSynchronizer):
    """Pushes take 50 ms, so the runner lags the generator by design."""

    async def push(self, frame, timestamp=None) -> None:
        await asyncio.sleep(0.05)
        await super().push(frame, timestamp)


async def _cover_scenario(
    stop_after: int,
    draw_seconds: float,
    closing: int,
    second_stop: int | None,
    sync: _CapturingSynchronizer,
    yield_records: list[str] | None = None,
) -> list[int]:
    async def scenario() -> None:
        engine = FilmEngine(draw_seconds=draw_seconds, closing=closing)
        gen = make_generator(engine, fps=100.0)
        if yield_records is not None:
            gen = _YieldRecorder(gen, yield_records)
        runner = _presented_runner(gen, sync)
        forward = asyncio.create_task(runner._forward_video())
        producers = []

        def sent() -> list[int]:
            return _positions(sync.pushed)

        def speech_sent() -> int:
            return sum(p in engine.speech_positions for p in sent())

        async def more_pictures(count: int) -> None:
            target = len(sent()) + count
            await _wait_until(lambda: len(sent()) >= target, progress=lambda: len(sent()))
            # Snapshot presentation at each synchronization point, as
            # the presentation-delay tests do: frames a clear drops
            # from the pending queue were pushed but never presented,
            # so the no-backwards property below is asserted on the
            # presented sequence (what a viewer sees), where drain
            # repeats correctly hold the last presented picture.
            sync.capture_pending()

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
                # Liveness is every picture sent, not the speech count:
                # between replies the producer spends stretches sending
                # only closing or rest pictures (and draining draws
                # queued before the stop), during which the speech
                # count is frozen for durations that scale with draw
                # backlog and runner speed. The predicate still waits
                # for the speech frames; a standstill (nothing sent at
                # all) still exhausts the turn allowance, and the
                # helper's total cap bounds a speech stall with other
                # frames flowing.
                await _wait_until(
                    lambda: speech_sent() >= before + stop_after,
                    progress=lambda: len(sent()),
                )
                producers[-1].cancel()
                runner._on_clear_buffer()
                if second_stop is not None:
                    await more_pictures(second_stop)
                    runner._on_clear_buffer()
                await more_pictures(12)
            sync.capture_pending()
        finally:
            for task in [forward, *producers]:
                task.cancel()
            await asyncio.gather(forward, *producers, return_exceptions=True)
            await gen.aclose()

        return _positions(sync.presented)

    return await scenario()


# Speech pictures of a 30-picture reply sent before the stop: before the
# first one, start, middle, end.
@pytest.mark.parametrize("stop_after", [0, 1, 12, 29])
# Slow draws outlast a frame period, so paced cover repeats fill the wait.
@pytest.mark.parametrize("draw_seconds", [0.0, 0.1])
@pytest.mark.parametrize("closing", [0, 5])
# Pictures sent between the two stops of a double interruption.
@pytest.mark.parametrize("second_stop", [None, 0, 2])
def test_sent_film_position_never_goes_back(
    stop_after: int, draw_seconds: float, closing: int, second_stop: int | None
) -> None:
    yield_records: list[str] = []
    positions = asyncio.run(
        _cover_scenario(
            stop_after,
            draw_seconds,
            closing,
            second_stop,
            _CapturingSynchronizer(),
            yield_records,
        )
    )
    back = [
        (index, positions[index - 3 : index + 3])
        for index in range(1, len(positions))
        if positions[index] < positions[index - 1]
    ]

    def _tag_of(record: str) -> int:
        return int(record.split("/", 1)[0]) if record[0].isdigit() else -1

    regressed_at = next(
        (
            i
            for i in range(1, len(yield_records))
            if 0 <= _tag_of(yield_records[i]) < _tag_of(yield_records[i - 1])
        ),
        None,
    )
    window = (
        yield_records[max(0, regressed_at - 6) : regressed_at + 8]
        if regressed_at is not None
        else yield_records[-8:]
    )
    assert not back, (
        f"film went back at (presented index, positions around): {back}; "
        f"presented={positions}; yields around regression: {window}"
    )


@pytest.mark.parametrize("second_stop", [0, None])
def test_sent_film_never_goes_back_with_slow_pushes(second_stop: int | None) -> None:
    """Same scenario with a synchronizer whose pushes take 50 ms, so
    the runner lags the generator the way a slow shared host does:
    presented tracking trails yielded frames by several pictures for
    sustained stretches, and no repeat or late picture may send the
    presented film backwards from there."""
    positions = asyncio.run(
        _cover_scenario(29, 0.1, 5, second_stop, _SlowPushSynchronizer())
    )
    back = [
        (index, positions[index - 3 : index + 3])
        for index in range(1, len(positions))
        if positions[index] < positions[index - 1]
    ]
    assert not back, (
        f"film went back at (presented index, positions around): {back}; "
        f"presented={positions}"
    )


def test_second_stop_drops_the_closing_pictures_it_supersedes() -> None:
    """A stop while closing pictures present drops the rest of that batch."""

    async def scenario() -> None:
        engine = FilmEngine(draw_seconds=0.0, closing=5)
        gen = make_generator(engine)
        agen = gen.__aiter__()
        sent: list = []

        async def next_item():
            item = await asyncio.wait_for(agen.__anext__(), timeout=5)
            if isinstance(item, rtc.VideoFrame):
                gen.note_presented_frame(item)
                sent.append(item)
            return item

        async def pictures(count: int) -> None:
            target = len(sent) + count
            while len(sent) < target:
                await next_item()

        try:
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.flush_segment()
            await pictures(3)
            gen.clear_buffer()
            while not isinstance(await next_item(), AudioSegmentEnd):
                pass
            await pictures(2)
            gen.clear_buffer()
            await pictures(12)
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

        positions = _positions(sent)
        assert positions == sorted(positions)

    asyncio.run(scenario())


# The reply segment still has its producer, or is one without (frames the
# engine already held): the two places that draw idle.
@pytest.mark.parametrize("producer", [True, False])
def test_stop_during_a_pump_wait_sends_closing_pictures_before_idle(
    producer: bool,
) -> None:
    """A stop lands after the covered pump came back empty, unseen so far.

    The interrupted segment end and its closing pictures must come before
    any new idle draw.
    """

    class HeldPumpEngine(FilmEngine):
        hold: threading.Event | None = None

        def __init__(self) -> None:
            super().__init__(draw_seconds=0.0, closing=5)
            self.landed = threading.Event()
            # The producer's top-up poke comes back empty at once.
            self.empty_first = 1 if producer else 0

        def pump_frames(self, presented=None) -> list[EngineFrame]:
            hold = self.hold
            if hold is None:
                return super().pump_frames(presented)
            if self.empty_first:
                self.empty_first -= 1
                return []
            hold.wait(5)
            self.hold = None
            self.landed.set()
            return []

    async def scenario() -> None:
        engine = HeldPumpEngine()
        if not producer:
            for _ in range(2):
                engine.feed(array("f", [0.3] * 960), 24000)
            engine.flush_tail()
        gen = make_generator(engine)
        agen = gen.__aiter__()
        sent: list = []

        async def next_item():
            item = await asyncio.wait_for(agen.__anext__(), timeout=5)
            if isinstance(item, rtc.VideoFrame):
                gen.note_presented_frame(item)
                sent.append(item)
            return item

        try:
            if producer:
                while len(sent) < 2:
                    await next_item()
                release = engine.hold = threading.Event()
                for frame in tone_frames(24000, 0.08):
                    await gen.push_audio(frame)
            else:
                while not sent:
                    await next_item()
                release = engine.hold = threading.Event()
            # A repeat (no serial) while the held pump runs.
            while True:
                item = await next_item()
                if isinstance(item, rtc.VideoFrame) and not hasattr(item, "_lingospeak_serial"):
                    if engine.empty_first == 0:
                        break
            release.set()
            await _wait_until(engine.landed.is_set)
            await asyncio.sleep(0.05)
            gen.clear_buffer()
            target = len(sent) + 12
            while len(sent) < target:
                await next_item()
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

        positions = _positions(sent)
        assert positions == sorted(positions)

    asyncio.run(scenario())


def test_waiting_late_picture_is_not_sent_after_a_newer_one() -> None:
    """A late picture kept for a repeat is dropped once a newer one is sent."""

    class LateThenIdleEngine(FilmEngine):
        """Three reply pictures, then a late one with an idle stand-in."""

        def __init__(self) -> None:
            super().__init__(draw_seconds=0.0, closing=0)
            self.pokes = 0

        def pump_frames(self, presented=None) -> list[EngineFrame]:
            self.pokes += 1
            if self.pokes == 1:
                return [self._picture(is_speech=True) for _ in range(3)]
            time.sleep(0.6 if self.pokes == 2 else 0.15)
            if self.pokes == 2:
                return [self._picture(is_speech=True), self._picture(idle=True)]
            return []

    async def scenario() -> None:
        engine = LateThenIdleEngine()
        gen = make_generator(engine, fps=25.0)
        agen = gen.__aiter__()
        sent: list = []

        try:
            # Too little audio for the held sound to outlast the slow draw.
            for frame in tone_frames(24000, 0.32):
                await gen.push_audio(frame)
            while len(sent) < 30:
                item = await asyncio.wait_for(agen.__anext__(), timeout=5)
                if isinstance(item, rtc.VideoFrame):
                    gen.note_presented_frame(item)
                    sent.append(item)
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

        positions = _positions(sent)
        assert positions == sorted(positions)

    asyncio.run(scenario())
