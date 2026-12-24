"""PCM-first API: raw buffers drive the generator with no AgentSession and
no input `rtc.AudioFrame`, through int16 and float paths alike."""

from __future__ import annotations

import asyncio
import math
from array import array

import pytest
from livekit import rtc
from livekit.agents.voice.avatar import AudioSegmentEnd

from livekit.plugins.lingospeak import (
    AvatarWorker,
    LingospeakAvatarConfig,
    LingospeakAvatarSession,
)
from livekit.plugins.lingospeak._resample import float_to_int16_bytes
from test_unit import FakeEngine, collect_until_segment_end, make_generator


def tone_floats(rate: int, seconds: float) -> array:
    total = int(rate * seconds)
    return array(
        "f",
        (0.3 * math.sin(2 * math.pi * 300 * i / rate) for i in range(total)),
    )


async def collect(gen, fake: FakeEngine):
    items = await collect_until_segment_end(gen.__aiter__())
    videos = [i for i in items if isinstance(i, rtc.VideoFrame)]
    audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
    assert isinstance(items[-1], AudioSegmentEnd)
    assert items[-1].interrupted is False
    assert fake.flush_count >= 1
    return videos, audios


def test_int16_bytes_at_odd_chunking_drive_a_segment() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            pcm = float_to_int16_bytes(tone_floats(16000, 0.4))
            view = memoryview(pcm)
            sent = 0
            while sent < len(view):
                n = min(777 * 2, len(view) - sent)
                await gen.push_pcm(view[sent : sent + n], 16000)
                sent += n
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200
            assert all(a.sample_rate == 48000 for a in audios)
            assert gen.stats["segments"] == 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_float_array_at_44100_resamples_to_the_published_rate() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            samples = tone_floats(44100, 0.4)
            await gen.push_pcm(samples[:10000], 44100)
            await gen.push_pcm(samples[10000:], 44100)
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len(videos) == 10
            assert sum(a.samples_per_channel for a in audios) == 19200
            assert fake.rate == 44100
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_int16_and_float64_arrays_and_a_second_segment() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            ints = array("h", (int(v * 32767) for v in tone_floats(24000, 0.2)))
            await gen.push_pcm(ints, 24000)
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len({bytes(v.data)[0] for v in videos if bytes(v.data)[0] != 255}) == 5
            assert sum(a.samples_per_channel for a in audios) == 9600

            doubles = array("d", tone_floats(24000, 0.2))
            await gen.push_pcm(doubles, 24000)
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            # Held repeats may precede/repeat speech pictures on a
            # later segment; distinct speech pictures are exact.
            assert len({bytes(v.data)[0] for v in videos if bytes(v.data)[0] != 255}) == 5
            assert sum(a.samples_per_channel for a in audios) == 9600
            assert gen.stats["segments"] == 2
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_stereo_int16_is_downmixed_by_averaging() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            # 16000 frames at 16 kHz stereo: L=16384, R=0, so mono is 0.25.
            interleaved = array("h", [16384, 0] * 16000)
            await gen.push_pcm(interleaved, 16000, num_channels=2)
            await gen.flush_segment()  # feeder barrier: feeds landed
            fed = fake.fed_samples()
            assert fed
            assert all(abs(v - 0.25) < 1e-6 for v in fed)
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len(videos) == 25
            assert sum(a.samples_per_channel for a in audios) == 48000
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_push_pcm_rejects_bad_inputs_without_opening_a_segment() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            with pytest.raises(ValueError, match="sample_rate"):
                await gen.push_pcm(array("f", [0.1]), 0)
            with pytest.raises(TypeError, match="push_pcm samples"):
                await gen.push_pcm("not a buffer", 16000)
            with pytest.raises(ValueError, match="num_channels"):
                await gen.push_pcm(array("f", [0.1]), 16000, num_channels=0)
            await gen.push_pcm(b"", 16000)
            assert gen.stats["segments"] == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_numpy_like_float32_buffer_is_accepted() -> None:
    class FakeBuffer:
        dtype = "float32"

        def __init__(self, samples: array) -> None:
            self._samples = samples

        def tobytes(self) -> bytes:
            return self._samples.tobytes()

    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            await gen.push_pcm(FakeBuffer(tone_floats(16000, 0.2)), 16000)
            await gen.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len(videos) == 5
            assert sum(a.samples_per_channel for a in audios) == 9600
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_session_and_worker_delegates_require_a_started_avatar() -> None:
    async def scenario() -> None:
        config = LingospeakAvatarConfig(avatar_package="unused")
        session = LingospeakAvatarSession(config)
        with pytest.raises(RuntimeError, match="not started"):
            await session.push_pcm(array("f", [0.1]), 16000)
        with pytest.raises(RuntimeError, match="not started"):
            await session.flush_segment()

        fake = FakeEngine()
        gen = make_generator(fake)
        session._generator = gen
        try:
            await session.push_pcm(float_to_int16_bytes(tone_floats(16000, 0.2)), 16000)
            await session.flush_segment()
            videos, audios = await collect(gen, fake)
            assert len(videos) == 5
            assert sum(a.samples_per_channel for a in audios) == 9600
        finally:
            await gen.aclose()
            session._generator = None

        worker = AvatarWorker(config)
        with pytest.raises(RuntimeError, match="not started"):
            await worker.push_pcm(array("f", [0.1]), 16000)
        with pytest.raises(RuntimeError, match="not started"):
            await worker.flush_segment()

    asyncio.run(scenario())


async def collect_two_segment_ends(gen):
    items = []
    ends = 0
    agen = gen.__aiter__()
    while ends < 2:
        item = await asyncio.wait_for(agen.__anext__(), timeout=5)
        items.append(item)
        if isinstance(item, AudioSegmentEnd):
            ends += 1
    return items


def test_pipelined_pcm_segments_each_get_their_end() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        finished: list = []
        gen.on(
            "playback_finished",
            lambda ev: finished.append((ev.playback_position, ev.interrupted)),
        )
        try:
            await gen.push_pcm(tone_floats(16000, 0.2), 16000)
            await gen.flush_segment()
            await gen.push_pcm(tone_floats(16000, 0.2), 16000)
            await gen.flush_segment()
            items = await collect_two_segment_ends(gen)
            ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
            assert [e.interrupted for e in ends] == [False, False]
            assert finished == [(0.2, False), (0.2, False)]
            assert gen.stats["segments"] == 2
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_pipelined_push_audio_segments_each_get_their_end() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        finished: list = []
        gen.on(
            "playback_finished",
            lambda ev: finished.append((ev.playback_position, ev.interrupted)),
        )
        try:
            for _segment in range(2):
                pcm = float_to_int16_bytes(tone_floats(16000, 0.2))
                await gen.push_audio(rtc.AudioFrame(pcm, 16000, 1, 3200))
                await gen.push_audio(AudioSegmentEnd(interrupted=False))
            items = await collect_two_segment_ends(gen)
            ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
            assert [e.interrupted for e in ends] == [False, False]
            assert finished == [(0.2, False), (0.2, False)]
            assert gen.stats["segments"] == 2
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_clear_before_drain_does_not_leak_into_next_segment() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        finished: list = []
        gen.on(
            "playback_finished",
            lambda ev: finished.append((ev.playback_position, ev.interrupted)),
        )
        try:
            await gen.push_pcm(tone_floats(16000, 0.4), 16000)
            await gen.flush_segment()
            assert gen.clear() == 0
            await gen.push_pcm(tone_floats(16000, 0.2), 16000)
            await gen.flush_segment()
            items = await collect_two_segment_ends(gen)
            ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
            assert [e.interrupted for e in ends] == [True, False]
            assert finished == [(0.2, False)]
            assert gen.stats["last_heard_ms"] == 200
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_push_audio_downmixes_stereo_frames() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            interleaved = array("h", [16384, 0] * 3200)
            frame = rtc.AudioFrame(interleaved.tobytes(), 16000, 2, 3200)
            await gen.push_audio(frame)
            await gen.flush_segment()  # feeder barrier: feeds landed
            fed = fake.fed_samples()
            assert len(fed) == 3200
            assert all(abs(v - 0.25) < 1e-6 for v in fed)
            await gen.flush_segment()
            items = await collect_until_segment_end(gen.__aiter__())
            audios = [i for i in items if isinstance(i, rtc.AudioFrame)]
            assert sum(a.samples_per_channel for a in audios) == 9600
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_idle_flush_segment_is_a_noop() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            await gen.flush_segment()
            item = await asyncio.wait_for(gen.__aiter__().__anext__(), timeout=3)
            assert isinstance(item, rtc.VideoFrame)
            assert fake.flush_count == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_double_flush_segment_yields_exactly_one_end() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            await gen.push_pcm(tone_floats(16000, 0.2), 16000)
            await gen.flush_segment()
            await gen.flush_segment()
            items = await collect_until_segment_end(gen.__aiter__())
            ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
            assert len(ends) == 1
            await gen.flush_segment()
            item = await asyncio.wait_for(gen.__aiter__().__anext__(), timeout=3)
            assert isinstance(item, rtc.VideoFrame)
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_odd_byte_splits_match_one_whole_push() -> None:
    async def scenario() -> None:
        pcm = float_to_int16_bytes(tone_floats(16000, 0.2))
        whole_fake = FakeEngine()
        whole = make_generator(whole_fake)
        split_fake = FakeEngine()
        split = make_generator(split_fake)
        try:
            await whole.push_pcm(pcm, 16000)
            sent = 0
            while sent < len(pcm):
                await split.push_pcm(pcm[sent : sent + 777], 16000)
                sent += 777
            assert list(split_fake.fed_samples()) == list(whole_fake.fed_samples())
        finally:
            await whole.aclose()
            await split.aclose()

    asyncio.run(scenario())


def test_stereo_splits_at_every_offset_match_one_whole_push() -> None:
    async def scenario() -> None:
        interleaved = array(
            "f", [v for i in range(640) for v in (i / 6400.0, 0.5 + i / 6400.0)]
        )
        whole_fake = FakeEngine()
        whole = make_generator(whole_fake)
        try:
            await whole.push_pcm(interleaved, 16000, num_channels=2)
            await whole.flush_segment()  # feeder barrier: feeds landed
            expected = list(whole_fake.fed_samples())
            assert len(expected) == 640
            for offset in range(8):
                split_fake = FakeEngine()
                split = make_generator(split_fake)
                try:
                    await split.push_pcm(interleaved[:offset], 16000, num_channels=2)
                    await split.push_pcm(interleaved[offset:], 16000, num_channels=2)
                    await split.flush_segment()  # feeder barrier
                    assert list(split_fake.fed_samples()) == expected, offset
                finally:
                    await split.aclose()
        finally:
            await whole.aclose()

    asyncio.run(scenario())


def test_float_memoryviews_are_read_on_their_format() -> None:
    async def scenario() -> None:
        for typecode in ("f", "d"):
            fake = FakeEngine()
            gen = make_generator(fake)
            try:
                samples = array(typecode, [0.25, -0.25] * 3200)
                await gen.push_pcm(memoryview(samples), 16000)
                await gen.flush_segment()  # feeder barrier: feeds landed
                fed = fake.fed_samples()
                assert len(fed) == 6400
                assert all(abs(v - 0.25) < 1e-6 or abs(v + 0.25) < 1e-6 for v in fed)
                assert fed[0] == pytest.approx(0.25, abs=1e-6)
            finally:
                await gen.aclose()

    asyncio.run(scenario())


def test_non_finite_float_samples_become_silence() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            samples = array("f", [0.25] * 3200)
            samples[100] = float("nan")
            samples[200] = float("inf")
            samples[300] = float("-inf")
            samples[400] = 2.0
            await gen.push_pcm(samples, 16000)
            await gen.flush_segment()  # feeder barrier: feeds landed
            fed = fake.fed_samples()
            assert fed[100] == 0.0
            assert fed[200] == 0.0
            assert fed[300] == 0.0
            assert fed[400] == pytest.approx(1.0)
            await gen.flush_segment()
            items = await collect_until_segment_end(gen.__aiter__())
            assert isinstance(items[-1], AudioSegmentEnd)
            assert items[-1].interrupted is False
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_float_to_int16_bytes_tolerates_non_finite_samples() -> None:
    data = float_to_int16_bytes(array("f", [float("nan"), float("inf"), 0.5]))
    assert len(data) == 6
    assert data[:4] == b"\x00\x00\x00\x00"


def test_push_pcm_rejects_non_integer_rates() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            for bad_rate in (16000.0, True, "16000"):
                with pytest.raises(ValueError, match="sample_rate"):
                    await gen.push_pcm(array("f", [0.1] * 640), bad_rate)  # type: ignore[arg-type]
            assert gen.stats["segments"] == 0
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_mid_segment_rate_change_is_rejected_across_segments_allowed() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            await gen.push_pcm(tone_floats(16000, 0.08), 16000)
            with pytest.raises(ValueError, match="constant within a segment"):
                await gen.push_pcm(array("f", [0.1] * 441), 44100)
            await gen.flush_segment()
            await gen.push_pcm(array("f", [0.1] * 4410), 44100)
            await gen.flush_segment()
            items = await collect_two_segment_ends(gen)
            ends = [i for i in items if isinstance(i, AudioSegmentEnd)]
            assert [e.interrupted for e in ends] == [False, False]
            assert gen.stats["segments"] == 2
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_segment_longer_than_the_cap_is_interrupted() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake, max_segment_seconds=0.1)
        try:
            await gen.push_pcm(tone_floats(16000, 0.4), 16000)
            item = await asyncio.wait_for(gen.__aiter__().__anext__(), timeout=3)
            assert isinstance(item, AudioSegmentEnd)
            assert item.interrupted is True
            # The engine interrupt is submitted by the feeder task, not
            # awaited by the push; poll briefly for it to land.
            for _ in range(50):
                if fake.interrupts >= 1:
                    break
                await asyncio.sleep(0.02)
            assert fake.interrupts >= 1
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_create_audio_output_rejects_a_non_integer_rate() -> None:
    session = LingospeakAvatarSession(LingospeakAvatarConfig(avatar_package="unused"))
    with pytest.raises(ValueError, match="sample_rate"):
        session.create_audio_output(None, sample_rate=24000.0)  # type: ignore[arg-type]


def test_push_audio_rejects_out_of_range_rates() -> None:
    async def scenario() -> None:
        fake = FakeEngine()
        gen = make_generator(fake)
        try:
            frame = rtc.AudioFrame(array("h", [0] * 160).tobytes(), 999999999, 1, 160)
            with pytest.raises(ValueError, match="sample_rate"):
                await gen.push_audio(frame)
        finally:
            await gen.aclose()

    asyncio.run(scenario())
