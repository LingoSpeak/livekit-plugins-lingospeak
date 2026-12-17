import { AudioFrame } from "@livekit/rtc-node";

/**
 * PCM conversion and chunking for `LingospeakAvatarSession.pushPcm`.
 *
 * Internal helpers (not exported from `src/index.ts`): they mirror the
 * Python generator's conversion rules (`_sanitize_floats` and
 * `float_to_int16_bytes` in `_resample.py`) without the generator's
 * downmix or resampling, which stay receiver-side in the Python worker.
 * Channels are preserved interleaved; the segment rate travels in the
 * stream attributes.
 */

export type PcmSamples =
  | Int16Array
  | Float32Array
  | Float64Array
  | Uint8Array;

export function validateSampleRate(
  sampleRate: unknown,
  name = "sampleRate",
  minimum = 1,
): number {
  if (
    typeof sampleRate !== "number" ||
    !Number.isInteger(sampleRate) ||
    sampleRate < minimum ||
    sampleRate > 384000
  ) {
    throw new RangeError(
      `${name} must be an integer between ${minimum} and 384000, got ${String(sampleRate)}`,
    );
  }
  return sampleRate;
}

export function validateNumChannels(numChannels: unknown): number {
  if (numChannels !== 1 && numChannels !== 2) {
    throw new RangeError(
      `numChannels must be 1 or 2, got ${String(numChannels)}`,
    );
  }
  return numChannels;
}

function roundHalfEven(value: number): number {
  const floor = Math.floor(value);
  const fraction = value - floor;
  if (fraction < 0.5) {
    return floor;
  }
  if (fraction > 0.5) {
    return floor + 1;
  }
  return floor % 2 === 0 ? floor : floor + 1;
}

function floatToInt16(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  const clamped = Math.max(-1, Math.min(1, value));
  return Math.max(-32768, Math.min(32767, roundHalfEven(clamped * 32767)));
}

function describeSamples(samples: unknown): string {
  if (samples === null) {
    return "null";
  }
  if (Array.isArray(samples)) {
    return "array";
  }
  return typeof samples;
}

export interface PcmCarryState {
  byteCarry: Uint8Array;
  sampleCarry: Int16Array;
}

/**
 * Holds split remainders across calls inside one segment: a trailing
 * odd byte from byte input and a trailing partial multi-channel frame.
 * Both are dropped by `reset()` (segment flush, clear, or error), so
 * any chunking inside a segment yields byte-identical wire bytes to
 * one whole-buffer push.
 */
export class PcmSegmentBuffer {
  #byteCarry = new Uint8Array(0);
  #sampleCarry = new Int16Array(0);

  reset(): void {
    this.#byteCarry = new Uint8Array(0);
    this.#sampleCarry = new Int16Array(0);
  }

  /** Captures the carries so a rejected push can restore them. */
  snapshotCarry(): PcmCarryState {
    return {
      byteCarry: this.#byteCarry.slice(),
      sampleCarry: this.#sampleCarry.slice(),
    };
  }

  restoreCarry(state: PcmCarryState): void {
    this.#byteCarry = state.byteCarry.slice();
    this.#sampleCarry = state.sampleCarry.slice();
  }

  /** Converts one chunk, returning only complete interleaved frames. */
  push(samples: PcmSamples, numChannels: number): Int16Array {
    validateNumChannels(numChannels);
    const values = this.#toInt16(samples);
    const combined =
      this.#sampleCarry.length === 0
        ? values
        : concatInt16(this.#sampleCarry, values);
    const usableLength =
      Math.floor(combined.length / numChannels) * numChannels;
    this.#sampleCarry = combined.slice(usableLength);
    if (usableLength === combined.length) {
      return combined;
    }
    return combined.slice(0, usableLength);
  }

  #toInt16(samples: PcmSamples): Int16Array {
    if (samples instanceof Uint8Array) {
      return this.#bytesToInt16(samples);
    }
    if (samples instanceof Int16Array) {
      return samples;
    }
    if (samples instanceof Float32Array) {
      const out = new Int16Array(samples.length);
      for (let i = 0; i < samples.length; i += 1) {
        out[i] = floatToInt16(samples[i]!);
      }
      return out;
    }
    if (samples instanceof Float64Array) {
      const out = new Int16Array(samples.length);
      for (let i = 0; i < samples.length; i += 1) {
        out[i] = floatToInt16(Math.fround(samples[i]!));
      }
      return out;
    }
    throw new TypeError(
      `pushPcm samples must be int16 or float PCM: Int16Array, Float32Array, ` +
        `Float64Array or Uint8Array (little-endian int16 bytes), got ${describeSamples(samples)}`,
    );
  }

  #bytesToInt16(samples: Uint8Array): Int16Array {
    const combined = new Uint8Array(this.#byteCarry.length + samples.length);
    combined.set(this.#byteCarry, 0);
    combined.set(samples, this.#byteCarry.length);
    const usableLength = combined.length - (combined.length % 2);
    this.#byteCarry =
      usableLength === combined.length
        ? new Uint8Array(0)
        : combined.slice(usableLength);
    const out = new Int16Array(usableLength / 2);
    for (let i = 0; i < out.length; i += 1) {
      const low = combined[i * 2]!;
      const high = combined[i * 2 + 1]!;
      const unsigned = low | (high << 8);
      out[i] = unsigned >= 32768 ? unsigned - 65536 : unsigned;
    }
    return out;
  }
}

function concatInt16(a: Int16Array, b: Int16Array): Int16Array {
  const out = new Int16Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

/**
 * One-shot conversion used by tests: converts with a fresh buffer, so a
 * trailing odd byte or partial multi-channel frame is dropped.
 */
export function pcmToInt16Interleaved(
  samples: PcmSamples,
  numChannels = 1,
): Int16Array {
  return new PcmSegmentBuffer().push(samples, numChannels);
}

/**
 * Splits converted samples into 40 ms `AudioFrame`s at the segment
 * rate. Each frame owns an exact `Int16Array` copy: the SDK writes
 * `frame.data.buffer` without honouring `byteOffset`, so a view into a
 * larger buffer would send the wrong bytes.
 */
export function chunkToFrames(
  data: Int16Array,
  sampleRate: number,
  numChannels: number,
): AudioFrame[] {
  validateSampleRate(sampleRate);
  validateNumChannels(numChannels);
  const samplesPerFrame = Math.max(1, Math.round(sampleRate * 0.04));
  const frameLength = samplesPerFrame * numChannels;
  const frames: AudioFrame[] = [];
  for (let offset = 0; offset < data.length; offset += frameLength) {
    const chunk = data.slice(offset, offset + frameLength);
    frames.push(
      new AudioFrame(
        chunk,
        sampleRate,
        numChannels,
        chunk.length / numChannels,
      ),
    );
  }
  return frames;
}
