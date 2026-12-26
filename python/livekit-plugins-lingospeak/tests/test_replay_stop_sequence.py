"""Replay: one reply, a stop, a second stop, silence, then a reply again.

The same scripted sequence is driven through the generator with the
fake engine of the other tests (pictures encode an ever-advancing
film position) on every line that carries it: the order of pictures
and sounds must be the same, and the film position must never go
back. The compressed event log is printed so a run on another line
can be compared event for event.
"""

from __future__ import annotations

import asyncio
import struct
import time
from array import array

from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak._engine import EngineFrame
from test_unit import FakeEngine, aclose_quietly, make_generator, tone_frames


class _ReplayEngine(FakeEngine):
    """Pictures encode an ever-advancing film position; stops draw closing."""

    def __init__(self, closing: int = 5) -> None:
        super().__init__()
        self.helper_version = "0.2.19"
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
            audio_rate=self.rate, audio=array("f", piece), is_speech=True, ends_reply=ends
        )
        self.speech_positions.add(self.position)
        return frame

    def interrupt(self, presented=None) -> None:
        super().interrupt(presented)
        self._closing_due = self.closing

    def pump_frames(self, presented=None) -> list[EngineFrame]:
        due, self._closing_due = self._closing_due, 0
        if due:
            return [
                self._picture(is_speech=False, ends_reply=step == due - 1)
                for step in range(due)
            ]
        return super().pump_frames(presented)

    def idle_frame(self, presented=None) -> EngineFrame:
        return self._picture(idle=True)


def test_replay_reply_stop_second_stop_silence_reply() -> None:
    async def scenario() -> None:
        engine = _ReplayEngine(closing=5)
        gen = make_generator(engine)
        agen = gen.__aiter__()
        events: list[tuple[str, str, object]] = []  # (phase, kind, detail)
        phase = "warm"

        async def next_item() -> object:
            item = await asyncio.wait_for(agen.__anext__(), timeout=10)
            if isinstance(item, rtc.VideoFrame):
                gen.note_presented_frame(item)
                pos = struct.unpack_from("<I", bytes(item.data))[0]
                events.append((phase, "V", pos))
            elif isinstance(item, AudioSegmentEnd):
                events.append((phase, "EI" if item.interrupted else "EN", None))
            elif isinstance(item, rtc.AudioFrame):
                silent = not any(item.data)
                events.append((phase, "A0" if silent else "A", None))
            return item

        async def videos(count: int) -> None:
            seen = sum(1 for _, kind, _ in events if kind == "V")
            while sum(1 for _, kind, _ in events if kind == "V") < seen + count:
                await next_item()

        async def until_end() -> None:
            while True:
                if isinstance(await next_item(), AudioSegmentEnd):
                    return

        try:
            await videos(3)  # idle before the first reply

            phase = "reply1"
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.flush_segment()
            await videos(3)

            phase = "stop1"
            gen.clear_buffer()
            await until_end()
            await videos(2)  # first closing pictures start

            phase = "stop2"
            gen.clear_buffer()
            await videos(8)  # the second stop's own closing, then idle

            phase = "silence"
            await videos(6)

            phase = "reply2"
            for frame in tone_frames(24000, 0.4):
                await gen.push_audio(frame)
            await gen.flush_segment()
            await until_end()
        finally:
            await aclose_quietly(agen)
            await gen.aclose()

        # Compressed log for cross-line comparison: consecutive kinds per
        # phase, with video positions as a first..last range.
        compressed: list[str] = []
        for ph, kind, detail in events:
            if compressed and compressed[-1][0] == ph and compressed[-1][1] == kind:
                compressed[-1][3] = detail
                compressed[-1][4] += 1
            else:
                compressed.append([ph, kind, detail, detail, 1])
        print(
            "REPLAY "
            + " ".join(
                f"{ph}:{kind}{first}..{last}x{n}" if kind == "V" else f"{ph}:{kind}x{n}"
                for ph, kind, first, last, n in compressed
            )
        )

        positions = [d for _, kind, d in events if kind == "V"]
        assert positions == sorted(positions), "film went back"
        by_phase: dict[str, list[str]] = {}
        for ph, kind, _ in events:
            by_phase.setdefault(ph, []).append(kind)
        # The first stop tells the interrupted end before its closing
        # pictures; the second stop (nothing speaking left to end)
        # presents no superseded closing picture before its own.
        assert by_phase["stop1"][0] == "EI"
        stop1_videos = [d for ph, kind, d in events if ph == "stop1" and kind == "V"]
        stop2_videos = [d for ph, kind, d in events if ph == "stop2" and kind == "V"]
        assert stop2_videos and stop2_videos[0] > stop1_videos[-1]
        # Speech sound only in the two replies; silence carries none.
        assert "A" in by_phase["reply1"] and "A" in by_phase["reply2"]
        assert "A" not in by_phase["silence"]
        # Both replies end normally unless stopped; reply2 ends normally.
        assert by_phase["reply2"][-1] == "EN"
        # No speech picture between the second stop and reply2's audio.
        stop2_at = events.index(next(e for e in events if e[0] == "stop2"))
        reply2_at = events.index(next(e for e in events if e[0] == "reply2"))
        between = [d for _, kind, d in events[stop2_at:reply2_at] if kind == "V"]
        assert not [p for p in between if p in engine.speech_positions]

    asyncio.run(scenario())
