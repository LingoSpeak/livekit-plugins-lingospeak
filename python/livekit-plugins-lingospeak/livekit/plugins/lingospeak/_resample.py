"""Sample conversion and streaming linear resampling between the engine and the room.

Engine frames carry 40 ms of reply audio at the reply's own rate (16 kHz in this plugin,
see `avatar.py`), while the published audio track is 48 kHz. The resampler keeps its
fractional read position across chunks, so a stream resamples identically in one call or
in per-frame calls, and `finish` flushes the exact tail for a reply's last frame.
"""

from __future__ import annotations

import math
import sys
from array import array


class Resampler:
    """Streaming linear-interpolation resampler for mono float samples in [-1, 1].

    Output positions are tracked in exact integer arithmetic (output index times the
    source rate, divided by the destination rate), so resampling a stream in per-frame
    chunks lands on precisely the same samples as one whole-stream call, with no float
    drift at chunk boundaries.
    """

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("sample rates must be positive")
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._buffer = array("f")
        self._base = 0
        self._next_out = 0
        self._last = 0.0

    def process(self, samples: array) -> array:
        """Resamples one chunk, keeping the fractional position for the next chunk."""
        if self.src_rate == self.dst_rate:
            if samples:
                self._last = float(samples[-1])
            return array("f", samples)
        self._buffer.extend(samples)
        end = self._base + len(self._buffer)
        out = array("f")
        while True:
            numerator = self._next_out * self.src_rate
            index = numerator // self.dst_rate
            if index + 1 >= end:
                break
            frac = (numerator % self.dst_rate) / self.dst_rate
            i = index - self._base
            out.append(self._buffer[i] * (1.0 - frac) + self._buffer[i + 1] * frac)
            self._next_out += 1
        drop = (self._next_out * self.src_rate) // self.dst_rate - self._base
        if drop > 0:
            del self._buffer[:drop]
            self._base += drop
        if self._buffer:
            self._last = float(self._buffer[-1])
        return out

    def finish(self) -> array:
        """Flushes the tail, holding the last sample past the end, and resets."""
        if self.src_rate == self.dst_rate:
            self._buffer = array("f")
            self._base = 0
            self._next_out = 0
            return array("f")
        out = array("f")
        end = self._base + len(self._buffer)
        while self._next_out * self.src_rate < end * self.dst_rate:
            numerator = self._next_out * self.src_rate
            index = numerator // self.dst_rate
            if index >= end - 1:
                out.append(self._last)
            else:
                frac = (numerator % self.dst_rate) / self.dst_rate
                i = index - self._base
                out.append(self._buffer[i] * (1.0 - frac) + self._buffer[i + 1] * frac)
            self._next_out += 1
        self._buffer = array("f")
        self._base = 0
        self._next_out = 0
        return out


def int16_to_float(data: bytes) -> array:
    """Converts little-endian int16 PCM bytes to mono float samples in [-1, 1]."""
    values = array("h")
    values.frombytes(data[: len(data) - len(data) % 2])
    if sys.byteorder == "big":
        values.byteswap()
    return array("f", (sample / 32768.0 for sample in values))


def float_to_int16_bytes(samples: array) -> bytes:
    """Converts mono float samples in [-1, 1] to little-endian int16 PCM bytes.

    Non-finite samples become silence instead of raising, so one bad
    sample from the engine or a float pipeline cannot kill the
    generator iterator.
    """

    def _convert(sample) -> int:
        value = float(sample)
        if not math.isfinite(value):
            return 0
        return max(-32768, min(32767, round(value * 32767.0)))

    values = array("h", (_convert(sample) for sample in samples))
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()
