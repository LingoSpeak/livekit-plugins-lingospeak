/**
 * Node `pushPcm` / `flushSegment` sender parity (issue 69, P4.1 slice 1):
 * the mock receiver is the Python-side wire contract, so segment
 * attributes and concatenated bytes are asserted on the wire. Rate is
 * preserved on the sender (the Python worker resamples its published
 * track) and channels are preserved (the worker downmixes).
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  LingospeakAvatarSession,
  type LingospeakAvatarSessionOptions,
} from "../src/avatar-session.js";
import {
  AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
  AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
} from "../src/constants.js";
import { chunkToFrames, pcmToInt16Interleaved, validateSampleRate } from "../src/pcm.js";
import {
  FakeRoom,
  concatChunks,
  nextTick,
  type ReceivedSegment,
} from "./mock-receiver.js";

initializeLogger({ pretty: false, level: "silent" });

class FakeAgentSession extends EventEmitter {
  _started = false;
  output: { audio: unknown } = { audio: null };
}

function resetSdkRpcStatics(): void {
  const sdk = DataStreamAudioOutput as unknown as {
    _playbackFinishedRpcRegistered: boolean;
    _playbackFinishedHandlers: Record<string, unknown>;
    _playbackStartedRpcRegistered: boolean;
    _playbackStartedHandlers: Record<string, unknown>;
  };
  sdk._playbackFinishedRpcRegistered = false;
  sdk._playbackFinishedHandlers = {};
  sdk._playbackStartedRpcRegistered = false;
  sdk._playbackStartedHandlers = {};
}

function int16Bytes(samples: Int16Array): Uint8Array {
  return new Uint8Array(
    samples.buffer.slice(samples.byteOffset, samples.byteOffset + samples.byteLength),
  );
}

function wireBytes(segment: ReceivedSegment): Uint8Array {
  return concatChunks(segment.chunks);
}

function wireInt16(segment: ReceivedSegment): Int16Array {
  const bytes = wireBytes(segment);
  return new Int16Array(
    bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  );
}

function expectedFloatToInt16(values: ArrayLike<number>): Int16Array {
  const out = new Int16Array(values.length);
  for (let i = 0; i < values.length; i += 1) {
    const value = values[i]!;
    if (!Number.isFinite(value)) {
      out[i] = 0;
      continue;
    }
    const scaled = Math.max(-1, Math.min(1, value)) * 32767;
    const floor = Math.floor(scaled);
    const fraction = scaled - floor;
    const rounded =
      fraction < 0.5
        ? floor
        : fraction > 0.5
          ? floor + 1
          : floor % 2 === 0
            ? floor
            : floor + 1;
    out[i] = Math.max(-32768, Math.min(32767, rounded));
  }
  return out;
}

function int16Tone(samples: number): Int16Array {
  const out = new Int16Array(samples);
  for (let i = 0; i < samples; i += 1) {
    out[i] = ((i * 37) % 20000) - 10000;
  }
  return out;
}

async function makeStarted(options: LingospeakAvatarSessionOptions = {}) {
  const room = new FakeRoom("lingospeak-avatar");
  const agent = new FakeAgentSession();
  const session = new LingospeakAvatarSession(options);
  await session.start(agent as unknown as AgentSession, room as unknown as Room);
  return { room, session };
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("wire attribute constants", () => {
  it("match the frozen receiver attribute names", () => {
    expect(AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE).toBe("sample_rate");
    expect(AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE).toBe("num_channels");
  });
});

describe("pushPcm conversion units (src/pcm.ts)", () => {
  it("converts non-finite, out-of-range and in-range floats per the rounding rule", () => {
    expect(
      pcmToInt16Interleaved(
        new Float32Array([Number.NaN, Infinity, -Infinity, 2.0, 0.5]),
      ),
    ).toEqual(new Int16Array([0, 0, 0, 32767, 16384]));
  });

  it("rounds half to even like Python round(), pinned with hand-computed literals", () => {
    // Hand-computed: 0.5 * 32767 = 16383.5 ties to even 16384;
    // -0.5 * 32767 = -16383.5 ties to even -16384. JS Math.round would
    // give -16383 for the negative tie, so this literal distinguishes
    // half-even from half-up.
    expect(pcmToInt16Interleaved(new Float32Array([0.5, -0.5]))).toEqual(
      new Int16Array([16384, -16384]),
    );
  });

  it("frounds Float64 input before converting, like Python array('f')", () => {
    // Hand-checked against float32 rounding: -0.997939999794 as a
    // double converts to -32699 directly, but Python first narrows it
    // to float32 (-0.9979400038719177), which converts to -32700.
    expect(pcmToInt16Interleaved(new Float64Array([-0.997939999794]))).toEqual(
      new Int16Array([-32700]),
    );
    expect(
      pcmToInt16Interleaved(new Float32Array([Math.fround(-0.997939999794)])),
    ).toEqual(new Int16Array([-32700]));
  });

  it("validateSampleRate accepts the bounds and rejects non-integers", () => {
    expect(validateSampleRate(1)).toBe(1);
    expect(validateSampleRate(384000)).toBe(384000);
    expect(() => validateSampleRate(384001)).toThrow(RangeError);
    expect(() => validateSampleRate(16000.5)).toThrow(/sampleRate/);
  });

  it("chunkToFrames slices 40 ms frames at the segment rate", () => {
    const frames = chunkToFrames(new Int16Array(800), 16000, 1);
    expect(frames.map((frame) => frame.samplesPerChannel)).toEqual([640, 160]);
    expect(frames[0]!.sampleRate).toBe(16000);
    expect(frames[0]!.channels).toBe(1);
  });
});

describe("pushPcm wire segments", () => {
  it("odd-byte Uint8Array chunking yields one segment byte-identical to a whole push", async () => {
    const { room, session } = await makeStarted();
    const whole = int16Tone(6400);
    const bytes = int16Bytes(whole);
    for (let offset = 0; offset < bytes.length; offset += 1554) {
      await session.pushPcm(bytes.subarray(offset, offset + 1554), 16000);
    }
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    const segment = room.receiver.segments[0]!;
    expect(segment.topic).toBe("lk.audio_stream");
    expect(segment.destinationIdentities).toEqual(["lingospeak-avatar"]);
    expect(segment.attributes).toEqual({ sample_rate: "16000", num_channels: "1" });
    expect(wireBytes(segment)).toEqual(bytes);
  });

  it("Float32 at 44100 Hz preserves rate and sample count with no resampling", async () => {
    const { room, session } = await makeStarted();
    const input = new Float32Array(4410);
    for (let i = 0; i < input.length; i += 1) {
      input[i] = ((i % 211) - 105) / 210;
    }
    await session.pushPcm(input.subarray(0, 2000), 44100);
    await session.pushPcm(input.subarray(2000), 44100);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    const segment = room.receiver.segments[0]!;
    expect(segment.attributes).toEqual({ sample_rate: "44100", num_channels: "1" });
    const wire = wireInt16(segment);
    expect(wire.length).toBe(input.length);
    expect(wire).toEqual(expectedFloatToInt16(input));
  });

  it("Int16Array then Float64Array segments carry their own rates", async () => {
    const { room, session } = await makeStarted();
    const first = int16Tone(1600);
    const second = new Float64Array(4800);
    for (let i = 0; i < second.length; i += 1) {
      second[i] = ((i % 97) - 48) / 96;
    }

    await session.pushPcm(first, 16000);
    await session.flushSegment();
    await session.pushPcm(second, 48000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(2);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(first));
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "48000",
      num_channels: "1",
    });
    expect(wireInt16(room.receiver.segments[1]!)).toEqual(expectedFloatToInt16(second));
  });

  it("stereo is preserved on the wire with true duration", async () => {
    const { room, session } = await makeStarted();
    const rate = 16000;
    const frames = 3200;
    const stereo = new Int16Array(frames * 2);
    for (let i = 0; i < frames; i += 1) {
      stereo[i * 2] = 16384;
      stereo[i * 2 + 1] = 0;
    }

    await session.pushPcm(stereo, rate, { numChannels: 2 });
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    const segment = room.receiver.segments[0]!;
    expect(segment.attributes).toEqual({ sample_rate: "16000", num_channels: "2" });
    expect(wireInt16(segment)).toEqual(stereo);
    expect(wireBytes(segment).byteLength / (2 * rate * 2)).toBeCloseTo(frames / rate, 10);
  });

  it("stereo splits at every sample offset 0..7 match the whole push", async () => {
    const whole = new Float32Array(16);
    for (let i = 0; i < whole.length; i += 1) {
      whole[i] = (((i * 29) % 200) - 100) / 200;
    }
    const expected = int16Bytes(pcmToInt16Interleaved(whole, 2));

    for (let offset = 0; offset <= 7; offset += 1) {
      const { room, session } = await makeStarted();
      await session.pushPcm(whole.subarray(0, offset), 16000, { numChannels: 2 });
      await session.pushPcm(whole.subarray(offset), 16000, { numChannels: 2 });
      await session.flushSegment();
      await nextTick();
      expect(room.receiver.segments, `offset ${offset}`).toHaveLength(1);
      expect(wireBytes(room.receiver.segments[0]!), `offset ${offset}`).toEqual(expected);
      resetSdkRpcStatics();
    }
  });

  it("odd-byte-offset Uint8Array subarrays respect byteOffset and carry the odd byte", async () => {
    const { room, session } = await makeStarted();
    const whole = int16Tone(3200);
    const bytes = int16Bytes(whole);

    await session.pushPcm(bytes.subarray(0, 7), 16000);
    await session.pushPcm(bytes.subarray(7), 16000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(bytes);
  });

  it("non-finite and out-of-range wire samples follow the conversion pins", async () => {
    const { room, session } = await makeStarted();
    const input = new Float32Array(16000);
    input[0] = 0.25;
    input[100] = Number.NaN;
    input[200] = Infinity;
    input[300] = -Infinity;
    input[400] = 2.0;

    await session.pushPcm(input, 16000);
    await session.flushSegment();
    await nextTick();

    const wire = wireInt16(room.receiver.segments[0]!);
    expect(wire[0]).toBe(8192);
    expect([wire[100], wire[200], wire[300], wire[400]]).toEqual([0, 0, 0, 32767]);
  });
});

describe("pushPcm validation and segment guards", () => {
  it("bad rates, types and channel counts reject and open no segment", async () => {
    const { room, session } = await makeStarted();
    const valid = int16Tone(160);

    for (const rate of [0, 16000.5, Number.NaN, 999999999]) {
      await expect(session.pushPcm(valid, rate)).rejects.toThrow(/sampleRate/);
    }
    await expect(session.pushPcm(valid, "16000" as unknown as number)).rejects.toThrow(
      /sampleRate/,
    );
    await expect(session.pushPcm("pcm" as unknown as Uint8Array, 16000)).rejects.toThrow(
      TypeError,
    );
    await expect(session.pushPcm("pcm" as unknown as Uint8Array, 16000)).rejects.toThrow(
      /pushPcm samples/,
    );
    await expect(session.pushPcm(valid, 16000, { numChannels: 0 })).rejects.toThrow(
      /numChannels/,
    );
    await expect(session.pushPcm(valid, 16000, { numChannels: 3 })).rejects.toThrow(
      /numChannels/,
    );
    await session.pushPcm(new Uint8Array(0), 16000);
    await nextTick();

    expect(room.receiver.segments).toHaveLength(0);
    expect(room.receiver.openWriter).toBeNull();
  });

  it("mid-segment rate change rejects, captures nothing, and is allowed after flush", async () => {
    const { room, session } = await makeStarted();
    await session.pushPcm(int16Tone(1600), 16000);
    const before = wireBytes({
      ...room.receiver.openWriter!.segment,
      chunks: room.receiver.openWriter!.chunks,
    });

    const rejection = session.pushPcm(int16Tone(4410), 44100);
    await expect(rejection).rejects.toThrow(/must stay constant within a segment/);
    await expect(session.pushPcm(int16Tone(4410), 44100)).rejects.toThrow(
      /flushSegment\(\)/,
    );
    expect(concatChunks(room.receiver.openWriter!.chunks)).toEqual(
      concatChunks([before]),
    );

    await session.flushSegment();
    await session.pushPcm(int16Tone(4410), 44100);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments.map((segment) => segment.attributes)).toEqual([
      { sample_rate: "16000", num_channels: "1" },
      { sample_rate: "44100", num_channels: "1" },
    ]);
  });

  it("idle flush is a no-op and double flush yields exactly one segment", async () => {
    const { room, session } = await makeStarted();
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);
    expect(room.receiver.openWriter).toBeNull();

    await session.pushPcm(int16Tone(1600), 16000);
    await session.flushSegment();
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
  });

  it("pipelined push/flush/push/flush without awaiting keeps segment order", async () => {
    const { room, session } = await makeStarted();
    const first = int16Tone(1600);
    const second = new Float32Array(4410).fill(0.25);

    const calls = [
      session.pushPcm(first, 16000),
      session.flushSegment(),
      session.pushPcm(second, 44100),
      session.flushSegment(),
    ];
    await Promise.all(calls);
    await nextTick();

    expect(room.receiver.segments).toHaveLength(2);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(first));
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "44100",
      num_channels: "1",
    });
    expect(wireInt16(room.receiver.segments[1]!)).toEqual(expectedFloatToInt16(second));
  });

  it("pushPcm and flushSegment before start() reject not-started; constructor validates sampleRate", async () => {
    const session = new LingospeakAvatarSession();
    await expect(session.pushPcm(int16Tone(160), 16000)).rejects.toThrow(/not started/);
    await expect(session.flushSegment()).rejects.toThrow(/not started/);
    await expect(session.pushPcm(int16Tone(160), 16000)).rejects.toThrow(
      /call start\(\) before pushPcm/,
    );
    expect(() => new LingospeakAvatarSession({ sampleRate: 24000.5 })).toThrow(
      /sampleRate/,
    );
    expect(() => new LingospeakAvatarSession({ sampleRate: 0 })).toThrow(/sampleRate/);
  });
});

describe("pushPcm capture failure", () => {
  it("resets carries and rate, clears the output, rethrows, and the next segment is intact", async () => {
    const { room, session } = await makeStarted();
    let armed = true;
    const originalOpenStream = room.receiver.openStream.bind(room.receiver);
    room.receiver.openStream = (opts) => {
      const writer = originalOpenStream(opts);
      const originalWrite = writer.write.bind(writer);
      writer.write = async (chunk) => {
        if (armed) {
          armed = false;
          throw new Error("mock writer failure");
        }
        return originalWrite(chunk);
      };
      return writer;
    };

    await expect(session.pushPcm(int16Tone(1600), 16000)).rejects.toThrow(
      /mock writer failure/,
    );
    await nextTick();

    const clean = int16Tone(4410);
    await session.pushPcm(clean, 44100);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "44100",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(clean));
  });
});

describe("pushPcm call-time snapshot", () => {
  it("mutating the caller buffer after the call does not change wire bytes", async () => {
    const { room, session } = await makeStarted();
    const samples = int16Tone(1600);
    const original = samples.slice();
    const pending = session.pushPcm(samples, 16000);
    samples.fill(9999);
    await pending;
    await session.flushSegment();
    await nextTick();
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(original));

    const buffer = Buffer.from(int16Bytes(int16Tone(1600)));
    const originalBytes = Uint8Array.from(buffer);
    const pendingBuffer = session.pushPcm(buffer, 16000);
    buffer.fill(0);
    await pendingBuffer;
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(2);
    expect(wireBytes(room.receiver.segments[1]!)).toEqual(originalBytes);
  });
});

describe("zero-usable pushes and carry restore", () => {
  it("skips rate guards when nothing is usable and restores carries on guard failure", async () => {
    const { room, session } = await makeStarted();
    await session.pushPcm(new Int16Array([1, 2]), 16000, { numChannels: 2 });

    await session.pushPcm(new Float32Array([0.5]), 44100, { numChannels: 2 });
    await session.pushPcm(new Int16Array(0), 44100, { numChannels: 2 });
    await session.pushPcm(new Int16Array([3]), 16000, { numChannels: 2 });

    await expect(
      session.pushPcm(new Int16Array([10, 20, 30]), 44100, { numChannels: 2 }),
    ).rejects.toThrow(/must stay constant within a segment/);

    await session.pushPcm(new Int16Array([4, 5]), 16000, { numChannels: 2 });
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(wireInt16(room.receiver.segments[0]!)).toEqual(
      new Int16Array([1, 2, 16384, 3, 4, 5]),
    );
  });
});

describe("flushSegment awaiting the SDK writer close", () => {
  // Mirrors the real rtc-node writer: the first close() stays pending
  // on a manually released gate, and a second concurrent close()
  // rejects fast (WritableStreamDefaultWriter behaviour). The gate is
  // deterministic macrotask timing with no wall-clock wait, and a
  // second close() call from production code fails the segment
  // assertions instead of passing silently.
  function gateWriterClose(room: FakeRoom) {
    const gate = Promise.withResolvers<void>();
    const calls = { total: 0 };
    const originalOpenStream = room.receiver.openStream.bind(room.receiver);
    room.receiver.openStream = (opts) => {
      const writer = originalOpenStream(opts);
      const originalClose = writer.close.bind(writer);
      const perWriter = { calls: 0 };
      writer.close = async () => {
        perWriter.calls += 1;
        calls.total += 1;
        if (perWriter.calls > 1) {
          throw new Error("WritableStreamDefaultWriter is already closing");
        }
        await gate.promise;
        return originalClose();
      };
      return writer;
    };
    return { release: () => gate.resolve(), calls };
  }

  async function macrotaskTurns(turns: number): Promise<void> {
    for (let i = 0; i < turns; i += 1) {
      const ticked = Promise.withResolvers<void>();
      setImmediate(ticked.resolve);
      await ticked.promise;
    }
  }

  it("does not resolve until the gated first close clears the writer, keeping segments separate", async () => {
    const { room, session } = await makeStarted();
    const gated = gateWriterClose(room);

    const first = int16Tone(1600);
    const second = new Int16Array(4410).fill(777);
    await session.pushPcm(first, 16000);

    let flushed = false;
    const flushPromise = session.flushSegment().then(() => {
      flushed = true;
    });
    await nextTick();
    await macrotaskTurns(5);
    expect(room.receiver.segments).toHaveLength(0);
    expect(flushed).toBe(false);
    gated.release();
    await flushPromise;
    expect(flushed).toBe(true);
    expect(room.receiver.segments).toHaveLength(1);
    expect(gated.calls.total).toBe(1);

    const pipelined = [
      session.pushPcm(second, 44100),
      session.flushSegment(),
      session.pushPcm(first, 16000),
      session.flushSegment(),
    ];
    await Promise.all(pipelined);
    await nextTick();

    expect(room.receiver.segments).toHaveLength(3);
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "44100",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[1]!)).toEqual(int16Bytes(second));
    expect(room.receiver.segments[2]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[2]!)).toEqual(int16Bytes(first));
    expect(gated.calls.total).toBe(3);
  });

  it("pushPcm waits for writer-clear after a direct output.flush() outside the queue", async () => {
    const { room, session } = await makeStarted();
    const gated = gateWriterClose(room);
    const first = int16Tone(1600);
    const second = new Int16Array(4410).fill(777);

    await session.pushPcm(first, 16000);
    session.audioOutput!.flush();

    let pushed = false;
    const pending = session.pushPcm(second, 44100).then(() => {
      pushed = true;
    });
    await nextTick();
    await macrotaskTurns(5);
    expect(pushed).toBe(false);

    gated.release();
    await pending;
    expect(pushed).toBe(true);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(2);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(first));
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "44100",
      num_channels: "1",
    });
    expect(wireBytes(room.receiver.segments[1]!)).toEqual(int16Bytes(second));
    expect(gated.calls.total).toBe(2);
  });

  // Deadline tests jump a fake wall clock past the 5 s writer-clear
  // deadline instead of waiting real seconds; setImmediate stays real
  // so the polling loop still turns.
  function jumpPastWriterDeadline(): void {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + 6000);
  }

  it("restores carries when the capture-start writer-clear times out", async () => {
    const { room, session } = await makeStarted();
    const gated = gateWriterClose(room);
    await session.pushPcm(new Int16Array([111, 222]), 16000, { numChannels: 2 });
    session.audioOutput!.flush();

    const failing = session.pushPcm(new Int16Array([333, 444, 555]), 16000, {
      numChannels: 2,
    });
    const rejection = expect(failing).rejects.toThrow(/timed out after 5000 ms/);
    await macrotaskTurns(3);
    jumpPastWriterDeadline();
    try {
      await rejection;
    } finally {
      vi.useRealTimers();
    }

    gated.release();
    await session.pushPcm(new Int16Array([444, 555]), 16000, { numChannels: 2 });
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(2);
    expect(wireInt16(room.receiver.segments[0]!)).toEqual(new Int16Array([111, 222]));
    expect(wireInt16(room.receiver.segments[1]!)).toEqual(new Int16Array([444, 555]));
  });

  it("second flushSegment awaits writer-clear after a first flush timed out", async () => {
    const { room, session } = await makeStarted();
    const gated = gateWriterClose(room);
    const first = int16Tone(1600);
    await session.pushPcm(first, 16000);

    const timedOut = session.flushSegment();
    const rejection = expect(timedOut).rejects.toThrow(/timed out after 5000 ms/);
    await macrotaskTurns(3);
    jumpPastWriterDeadline();
    try {
      await rejection;
    } finally {
      vi.useRealTimers();
    }

    let flushed = false;
    const second = session.flushSegment().then(() => {
      flushed = true;
    });
    await macrotaskTurns(5);
    expect(flushed).toBe(false);
    expect(room.receiver.segments).toHaveLength(0);

    gated.release();
    await second;
    expect(flushed).toBe(true);
    expect(room.receiver.segments).toHaveLength(1);
    expect(wireBytes(room.receiver.segments[0]!)).toEqual(int16Bytes(first));

    const secondSegment = new Int16Array(4410).fill(777);
    await session.pushPcm(secondSegment, 44100);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(2);
    expect(wireBytes(room.receiver.segments[1]!)).toEqual(int16Bytes(secondSegment));
  });

  it("flushSegment surfaces a rejecting writer close without an unhandled rejection", async () => {
    const { room, session } = await makeStarted();
    const originalOpenStream = room.receiver.openStream.bind(room.receiver);
    room.receiver.openStream = (opts) => {
      const writer = originalOpenStream(opts);
      writer.close = async () => {
        throw new Error("mock sink close failure");
      };
      return writer;
    };

    await session.pushPcm(int16Tone(1600), 16000);
    await expect(session.flushSegment()).rejects.toThrow(/mock sink close failure/);
    await macrotaskTurns(3);
    await nextTick();

    await session.pushPcm(int16Tone(1600), 16000);
  });

  it("capture-error path surfaces the write error when the writer close also rejects", async () => {
    const { room, session } = await makeStarted();
    let writeArmed = true;
    const originalOpenStream = room.receiver.openStream.bind(room.receiver);
    room.receiver.openStream = (opts) => {
      const writer = originalOpenStream(opts);
      const originalWrite = writer.write.bind(writer);
      writer.write = async (chunk) => {
        if (writeArmed) {
          writeArmed = false;
          throw new Error("mock writer failure");
        }
        return originalWrite(chunk);
      };
      writer.close = async () => {
        throw new Error("mock sink close failure");
      };
      return writer;
    };

    await expect(session.pushPcm(int16Tone(1600), 16000)).rejects.toThrow(
      /mock writer failure/,
    );
    await macrotaskTurns(3);
    await nextTick();

    await session.pushPcm(int16Tone(1600), 16000);
    await expect(session.flushSegment()).rejects.toThrow(/mock sink close failure/);
  });
});

describe("framework captureFrame rate validation (G3)", () => {
  it("rejects an out-of-range AudioFrame rate before it reaches the wire", async () => {
    const { room, session } = await makeStarted();
    await expect(
      session.audioOutput!.captureFrame(
        new AudioFrame(new Int16Array(4).fill(1), 999999999, 1, 4),
      ),
    ).rejects.toThrow(/integer between 1000 and 384000/);
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);
  });

  it("rejects a sub-1000 Hz framework frame locally (wire floor)", async () => {
    const { room, session } = await makeStarted();
    await expect(
      session.audioOutput!.captureFrame(
        new AudioFrame(new Int16Array(4).fill(1), 999, 1, 4),
      ),
    ).rejects.toThrow(/integer between 1000 and 384000/);
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);
  });
});

describe("sample container types (G4)", () => {
  it("rejects DataView and bare ArrayBuffer naming the accepted typed arrays", async () => {
    const { room, session } = await makeStarted();
    for (const samples of [new DataView(new ArrayBuffer(4)), new ArrayBuffer(4)]) {
      await expect(
        session.pushPcm(samples as unknown as Int16Array, 16000),
      ).rejects.toThrow(/Int16Array, Float32Array, Float64Array or Uint8Array/);
    }
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);
  });
});

describe("preset sender identity (G5)", () => {
  it("rejects a preset senderIdentity that is not the local participant", async () => {
    const room = new FakeRoom("lingospeak-avatar");
    const session = new LingospeakAvatarSession({
      senderIdentity: "someone-else",
    });
    expect(() => session.createAudioOutput(room as unknown as Room)).toThrow(
      /does not match the room local participant identity/,
    );
    const agent = new FakeAgentSession();
    await expect(
      session.start(agent as unknown as AgentSession, room as unknown as Room),
    ).rejects.toThrow(/does not match/);
    expect(agent.output.audio).toBeNull();
    expect(session.audioOutput).toBeNull();
  });

  it("defers the preset check while the room has no local identity, then enforces it at send", async () => {
    const room = new FakeRoom("lingospeak-avatar");
    const local = room.localParticipant as unknown as {
      identity: string | undefined;
    };
    local.identity = undefined;
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession({
      senderIdentity: "agent-under-test",
    });
    expect(() => session.createAudioOutput(room as unknown as Room)).not.toThrow();
    await session.start(agent as unknown as AgentSession, room as unknown as Room);
    local.identity = "someone-else";
    await expect(session.pushPcm(int16Tone(160), 16000)).rejects.toThrow(
      /does not match the room local participant identity/,
    );
    local.identity = "agent-under-test";
    await session.pushPcm(int16Tone(1600), 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
  });

  it("accepts a preset senderIdentity equal to the local participant", async () => {
    const { room, session } = await makeStarted({
      senderIdentity: "agent-under-test",
    });
    await session.pushPcm(int16Tone(1600), 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
  });
});

describe("segment cap (G5)", () => {
  it("interrupts the open segment and drops the push that exceeds the cap", async () => {
    const { room, session } = await makeStarted({ maxSegmentSeconds: 0.05 });
    await session.pushPcm(int16Tone(40), 1000);
    await session.pushPcm(int16Tone(20), 1000);
    await session.pushPcm(int16Tone(10), 1000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.clearCount).toBe(1);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(1);
    expect(wireInt16(room.receiver.segments[0]!)).toHaveLength(10);
  });

  it("caps framework captures the same way, dropping the frame that exceeds the cap", async () => {
    const { room, session } = await makeStarted({ maxSegmentSeconds: 0.05 });
    const output = session.audioOutput!;
    await output.captureFrame(new AudioFrame(int16Tone(40), 1000, 1, 40));
    await output.captureFrame(new AudioFrame(int16Tone(20), 1000, 1, 20));
    await output.captureFrame(new AudioFrame(int16Tone(10), 1000, 1, 10));
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.clearCount).toBe(1);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(1);
    expect(wireInt16(room.receiver.segments[0]!)).toHaveLength(10);
  });

  it("counts pushPcm and captureFrame toward one mixed-segment cap", async () => {
    const { room, session } = await makeStarted({ maxSegmentSeconds: 0.05 });
    await session.pushPcm(int16Tone(40), 1000);
    await session.audioOutput!.captureFrame(new AudioFrame(int16Tone(20), 1000, 1, 20));
    await session.pushPcm(int16Tone(10), 1000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.clearCount).toBe(1);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(1);
    expect(wireInt16(room.receiver.segments[0]!)).toHaveLength(10);
  });

  it("a cap of 0 disables the limit", async () => {
    const { room, session } = await makeStarted({ maxSegmentSeconds: 0 });
    await session.pushPcm(int16Tone(4000), 1000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.clearCount).toBe(0);
    expect(room.receiver.segments).toHaveLength(1);
    expect(wireInt16(room.receiver.segments[0]!)).toHaveLength(4000);
  });

  it("rejects an invalid maxSegmentSeconds at construction", () => {
    expect(() => new LingospeakAvatarSession({ maxSegmentSeconds: -1 })).toThrow(
      RangeError,
    );
    expect(() => new LingospeakAvatarSession({ maxSegmentSeconds: Number.NaN })).toThrow(
      RangeError,
    );
  });
});

describe("segment tracking scope", () => {
  it("standalone createAudioOutput captures do not touch session segment tracking", async () => {
    const { room, session } = await makeStarted();
    const standalone = session.createAudioOutput(room as unknown as Room);
    await standalone.captureFrame(
      new AudioFrame(new Int16Array(441).fill(5), 44100, 1, 441),
    );

    await session.pushPcm(int16Tone(1600), 16000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
  });
});
