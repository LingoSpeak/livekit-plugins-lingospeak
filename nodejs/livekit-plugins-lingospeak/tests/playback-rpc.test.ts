/**
 * Pure-logic tests for the playback RPC handlers factored out in
 * `src/playback-rpc.ts`: payload parsing, caller filtering, and the
 * per-room/per-output binding that makes same-process rejoin work
 * (each join creates handlers bound to that join's output, so a later
 * room never dispatches to an earlier output).
 */
import type { PlaybackFinishedEvent } from "@livekit/agents";
import { RoomEvent, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { describe, expect, it } from "vitest";
import { RPC_PLAYBACK_FINISHED, RPC_PLAYBACK_SCHEDULED } from "../src/constants.js";
import { MAX_SCHEDULE_PAYLOAD_BYTES as INDEX_MAX_SCHEDULE_PAYLOAD_BYTES } from "../src/index.js";
import { nextTick } from "./mock-receiver.js";
import {
  MAX_PLAYBACK_POSITION_SECONDS,
  MAX_SCHEDULE_PAYLOAD_BYTES,
  MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH,
  createPlaybackFinishedHandler,
  createPlaybackScheduledHandler,
  createPlaybackStartedHandler,
  registerPlaybackRpcHandlers,
  parsePlaybackFinishedPayload,
  parsePlaybackScheduledPayload,
  type PlaybackFinishedPayload,
  type PlaybackRpcHandler,
  type PlaybackRpcTarget,
  type PlaybackScheduledPayload,
} from "../src/playback-rpc.js";

class RecordingTarget implements PlaybackRpcTarget {
  readonly startedAt: number[] = [];
  readonly finished: PlaybackFinishedPayload[] = [];
  readonly scheduled: PlaybackScheduledPayload[] = [];

  onPlaybackStarted(createdAt: number): void {
    this.startedAt.push(createdAt);
  }

  onPlaybackFinished(options: PlaybackFinishedEvent): void {
    this.finished.push({ ...options } as PlaybackFinishedPayload);
  }

  onPlaybackScheduled(event: PlaybackScheduledPayload): void {
    this.scheduled.push({ ...event });
  }
}

const SCHEDULED_VALID = {
  segment_seq: 3,
  frame_index: 7,
  play_at_ms: 1790000000120,
  sample_rate: 24000,
  samples_per_frame: 960,
};

function scheduledPayload(overrides: Record<string, unknown> = {}): string {
  return JSON.stringify({ ...SCHEDULED_VALID, ...overrides });
}

const RECEIVED_MS = 1111;
const MONOTONIC_MS = 2222;
const fixedClocks = [() => RECEIVED_MS, () => MONOTONIC_MS] as const;

describe("parsePlaybackFinishedPayload", () => {
  it("parses the snake_case wire payload and stamps receipt times", () => {
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: 1.72,
          interrupted: true,
          synchronized_transcript: "hello",
        }),
        ...fixedClocks,
      ),
    ).toEqual({
      playbackPosition: 1.72,
      interrupted: true,
      synchronizedTranscript: "hello",
      receivedAtMs: RECEIVED_MS,
      monotonicMs: MONOTONIC_MS,
    });
  });

  it("falls back to camelCase fields", () => {
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playbackPosition: 0.5,
          interrupted: false,
          synchronizedTranscript: "hi",
        }),
        ...fixedClocks,
      ),
    ).toEqual({
      playbackPosition: 0.5,
      interrupted: false,
      synchronizedTranscript: "hi",
      receivedAtMs: RECEIVED_MS,
      monotonicMs: MONOTONIC_MS,
    });
  });

  it("defaults missing fields like the SDK parser", () => {
    const defaults = {
      playbackPosition: 0,
      interrupted: false,
      synchronizedTranscript: undefined,
      receivedAtMs: RECEIVED_MS,
      monotonicMs: MONOTONIC_MS,
    };
    expect(parsePlaybackFinishedPayload("{}", ...fixedClocks)).toEqual(defaults);
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: 1.5,
          interrupted: true,
          synchronized_transcript: null,
        }),
        ...fixedClocks,
      ),
    ).toEqual({ ...defaults, playbackPosition: 1.5, interrupted: true });
  });

  it("returns null for invalid JSON and non-object payloads", () => {
    for (const payload of ["not json", "", "null", "[]", "[1,2]", '"text"', "42", "true"]) {
      expect(parsePlaybackFinishedPayload(payload, ...fixedClocks)).toBeNull();
    }
  });

  it("returns null for wrong-typed or non-finite present fields", () => {
    for (const body of [
      { playback_position: "1.2", interrupted: false },
      { playback_position: true, interrupted: false },
      { playback_position: null, interrupted: false },
      { playback_position: 1, interrupted: "yes" },
      { playback_position: 1, interrupted: 0 },
      { playback_position: 1, interrupted: false, synchronized_transcript: 42 },
      { playbackPosition: "1.2", interrupted: false },
    ]) {
      expect(
        parsePlaybackFinishedPayload(JSON.stringify(body), ...fixedClocks),
      ).toBeNull();
    }
    expect(
      parsePlaybackFinishedPayload(
        '{"playback_position":1e400,"interrupted":false}',
        ...fixedClocks,
      ),
    ).toBeNull();
  });

  it("clamps playback position to [0, MAX_PLAYBACK_POSITION_SECONDS]", () => {
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: -3, interrupted: false }),
        ...fixedClocks,
      ),
    ).toMatchObject({ playbackPosition: 0 });
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: 1e9, interrupted: false }),
        ...fixedClocks,
      ),
    ).toMatchObject({ playbackPosition: MAX_PLAYBACK_POSITION_SECONDS });
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: 2.5, interrupted: false }),
        ...fixedClocks,
      ),
    ).toMatchObject({ playbackPosition: 2.5 });
  });

  it("truncates synchronized transcript to the cap", () => {
    const long = "x".repeat(MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH + 5);
    const parsed = parsePlaybackFinishedPayload(
      JSON.stringify({
        playback_position: 1,
        interrupted: false,
        synchronized_transcript: long,
      }),
      ...fixedClocks,
    );
    expect(parsed?.synchronizedTranscript).toHaveLength(
      MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH,
    );
  });

  it("with a pushed-duration bound, clamps within 1.0 s of slack and rejects beyond it", () => {
    const opts = { maxPositionSeconds: 2.0 };
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: 1.5, interrupted: false }),
        ...fixedClocks,
        opts,
      ),
    ).toMatchObject({ playbackPosition: 1.5 });
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: 2.04, interrupted: false }),
        ...fixedClocks,
        opts,
      ),
    ).toMatchObject({ playbackPosition: 2.0 });
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({ playback_position: 3.0, interrupted: false }),
        ...fixedClocks,
        opts,
      ),
    ).toMatchObject({ playbackPosition: 2.0 });
    for (const position of [3.5, 99.0, -1.0]) {
      expect(
        parsePlaybackFinishedPayload(
          JSON.stringify({ playback_position: position, interrupted: false }),
          ...fixedClocks,
          opts,
        ),
      ).toBeNull();
    }
    expect(parsePlaybackFinishedPayload("{}", ...fixedClocks, opts)).toMatchObject({
      playbackPosition: 0,
    });
  });

  it("without a bound (or with a non-finite one) keeps the global clamp", () => {
    for (const opts of [
      undefined,
      {},
      { maxPositionSeconds: Number.NaN },
      { maxPositionSeconds: -1 },
    ]) {
      expect(
        parsePlaybackFinishedPayload(
          JSON.stringify({ playback_position: -3, interrupted: false }),
          ...fixedClocks,
          opts,
        ),
      ).toMatchObject({ playbackPosition: 0 });
      expect(
        parsePlaybackFinishedPayload(
          JSON.stringify({ playback_position: 1e9, interrupted: false }),
          ...fixedClocks,
          opts,
        ),
      ).toMatchObject({ playbackPosition: MAX_PLAYBACK_POSITION_SECONDS });
    }
  });

  it("ignores worker-stamped wire timestamps, always using local clocks", () => {
    for (const stamps of [
      { received_at_ms: 999000, monotonic_ms: 888000 },
      { receivedAtMs: 777000, monotonicMs: 666000 },
      { received_at_ms: "soon", monotonic_ms: null },
      { received_at_ms: -1, monotonic_ms: 1e12 },
    ]) {
      expect(
        parsePlaybackFinishedPayload(
          JSON.stringify({ playback_position: 1, interrupted: false, ...stamps }),
          ...fixedClocks,
        ),
      ).toMatchObject({ receivedAtMs: RECEIVED_MS, monotonicMs: MONOTONIC_MS });
    }
  });
});

describe("playback RPC handlers", () => {
  it("finished handler forwards the parsed payload and returns ok", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
    );

    const result = await handler({
      callerIdentity: "lingospeak-avatar",
      payload: JSON.stringify({ playback_position: 0.8, interrupted: false }),
    });

    expect(result).toBe("ok");
    expect(target.finished).toEqual([
      {
        playbackPosition: 0.8,
        interrupted: false,
        synchronizedTranscript: undefined,
        receivedAtMs: RECEIVED_MS,
        monotonicMs: MONOTONIC_MS,
      },
    ]);
  });

  it("finished handler rejects other callers without forwarding", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackFinishedHandler(target, "lingospeak-avatar");

    const result = await handler({
      callerIdentity: "someone-else",
      payload: JSON.stringify({ playback_position: 0.8, interrupted: false }),
    });

    expect(result).toBe("reject");
    expect(target.finished).toEqual([]);
  });

  it("finished handler rejects invalid payloads without emitting finished", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
    );

    for (const payload of [
      "not json",
      "",
      "null",
      "[]",
      '"text"',
      JSON.stringify({ playback_position: "1.2", interrupted: false }),
      '{"playback_position":1e400,"interrupted":false}',
      JSON.stringify({ playback_position: 1, interrupted: "yes" }),
    ]) {
      await expect(
        handler({ callerIdentity: "lingospeak-avatar", payload }),
      ).resolves.toBe("reject");
    }
    expect(target.finished).toEqual([]);
  });

  it("finished handler clamps out-of-range positions and caps transcripts", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
    );

    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({
          playback_position: -2,
          interrupted: false,
          synchronized_transcript: "x".repeat(
            MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH + 1,
          ),
        }),
      }),
    ).resolves.toBe("ok");
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: 1e9, interrupted: true }),
      }),
    ).resolves.toBe("ok");

    expect(target.finished[0]!.playbackPosition).toBe(0);
    expect(target.finished[0]!.synchronizedTranscript).toHaveLength(
      MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH,
    );
    expect(target.finished[1]!.playbackPosition).toBe(
      MAX_PLAYBACK_POSITION_SECONDS,
    );
  });

  it("finished handler ignores wire timestamps and keeps monotonic stamps non-decreasing", async () => {
    const target = new RecordingTarget();
    let monotonic = 5000;
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      () => RECEIVED_MS,
      () => monotonic,
    );

    await handler({
      callerIdentity: "lingospeak-avatar",
      payload: JSON.stringify({
        playback_position: 1,
        interrupted: false,
        received_at_ms: 999000,
        monotonic_ms: 888000,
      }),
    });
    monotonic = 4000;
    await handler({
      callerIdentity: "lingospeak-avatar",
      payload: JSON.stringify({ playback_position: 1, interrupted: false }),
    });

    expect(target.finished.map((f) => f.receivedAtMs)).toEqual([
      RECEIVED_MS,
      RECEIVED_MS,
    ]);
    expect(target.finished.map((f) => f.monotonicMs)).toEqual([5000, 5000]);
  });

  it("started handler forwards the injected timestamp and returns ok", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackStartedHandler(
      target,
      "lingospeak-avatar",
      () => 12345,
    );

    const result = await handler({ callerIdentity: "lingospeak-avatar", payload: "" });

    expect(result).toBe("ok");
    expect(target.startedAt).toEqual([12345]);
  });

  it("started handler rejects other callers without forwarding", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackStartedHandler(
      target,
      "lingospeak-avatar",
      () => 12345,
    );

    const result = await handler({ callerIdentity: "intruder", payload: "" });

    expect(result).toBe("reject");
    expect(target.startedAt).toEqual([]);
  });

  it("finished handler with a bound rejects out-of-range positions without emitting", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
      () => 2.0,
    );

    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: 1.5, interrupted: false }),
      }),
    ).resolves.toBe("ok");
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: 2.04, interrupted: true }),
      }),
    ).resolves.toBe("ok");
    expect(target.finished.map((f) => f.playbackPosition)).toEqual([1.5, 2.0]);

    for (const [callerIdentity, payload] of [
      ["lingospeak-avatar", JSON.stringify({ playback_position: 99.0, interrupted: false })],
      ["lingospeak-avatar", JSON.stringify({ playback_position: -1.0, interrupted: false })],
      ["lingospeak-avatar", '{"playback_position":NaN,"interrupted":false}'],
      ["lingospeak-avatar", '{"playback_position":Infinity,"interrupted":false}'],
      ["lingospeak-avatar", JSON.stringify({ playback_position: 1.0, interrupted: 1 })],
      ["lingospeak-avatar", JSON.stringify({ playback_position: 1.0, interrupted: "yes" })],
      ["lingospeak-avatar", "not json"],
      ["lingospeak-avatar", "[1.5,false]"],
      [
        "someone-else",
        JSON.stringify({ playback_position: 1.0, interrupted: false }),
      ],
    ] as const) {
      await expect(handler({ callerIdentity, payload })).resolves.toBe("reject");
    }
    expect(target.finished).toHaveLength(2);
  });

  it("finished handler reads the bound at receipt time", async () => {
    const target = new RecordingTarget();
    let bound: number | undefined = 2.0;
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
      () => bound,
    );
    const five = JSON.stringify({ playback_position: 5, interrupted: false });

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: five }),
    ).resolves.toBe("reject");
    bound = 10;
    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: five }),
    ).resolves.toBe("ok");
    bound = undefined;
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: 1e9, interrupted: false }),
      }),
    ).resolves.toBe("ok");
    expect(target.finished.map((f) => f.playbackPosition)).toEqual([
      5,
      MAX_PLAYBACK_POSITION_SECONDS,
    ]);
  });

  it("finished handler counts destination-caller parse rejects only", async () => {
    const target = new RecordingTarget();
    let rejected = 0;
    const handler = createPlaybackFinishedHandler(
      target,
      "lingospeak-avatar",
      ...fixedClocks,
      undefined,
      () => {
        rejected += 1;
      },
    );
    const valid = JSON.stringify({ playback_position: 0.8, interrupted: false });

    await expect(
      handler({ callerIdentity: "someone-else", payload: valid }),
    ).resolves.toBe("reject");
    expect(rejected).toBe(0);

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: "not json" }),
    ).resolves.toBe("reject");
    expect(rejected).toBe(1);

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: valid }),
    ).resolves.toBe("ok");
    expect(rejected).toBe(1);
    expect(target.finished).toHaveLength(1);
  });

  it("rebinding: each room's handler forwards only to its own output", async () => {
    // Mirrors registerPlaybackRpcHandlers on rejoin: the handler
    // registered on the new room is bound to the new output, and the
    // old room's handler keeps forwarding to the old output.
    const first = new RecordingTarget();
    const second = new RecordingTarget();
    const roomHandlers: Record<string, PlaybackRpcHandler> = {
      "room-1": createPlaybackFinishedHandler(first, "lingospeak-avatar"),
      "room-2": createPlaybackFinishedHandler(second, "lingospeak-avatar"),
    };

    const payload = JSON.stringify({ playback_position: 1.2, interrupted: false });
    await expect(
      roomHandlers["room-2"]!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");
    await expect(
      roomHandlers["room-1"]!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");

    expect(second.finished).toHaveLength(1);
    expect(first.finished).toHaveLength(1);
    expect(second.finished[0]!.playbackPosition).toBe(1.2);
    expect(first.finished[0]!.playbackPosition).toBe(1.2);
  });
});

describe("parsePlaybackScheduledPayload", () => {
  it("parses the exact five-key snake_case payload and stamps receipt times from local clocks", () => {
    expect(
      parsePlaybackScheduledPayload(
        scheduledPayload(),
        () => 1700000001000,
        () => 42.5,
      ),
    ).toEqual({
      playAtMs: 1790000000120,
      segmentSeq: 3,
      frameIndex: 7,
      sampleRate: 24000,
      samplesPerFrame: 960,
      receivedAtMs: 1700000001000,
      monotonicMs: 42.5,
    });
  });

  it("accepts a payload of exactly 4096 bytes and rejects one byte more", () => {
    const valid = scheduledPayload();
    const atCap = valid + " ".repeat(MAX_SCHEDULE_PAYLOAD_BYTES - Buffer.byteLength(valid));
    expect(Buffer.byteLength(atCap)).toBe(MAX_SCHEDULE_PAYLOAD_BYTES);
    expect(parsePlaybackScheduledPayload(atCap, ...fixedClocks)).not.toBeNull();
    expect(parsePlaybackScheduledPayload(`${atCap} `, ...fixedClocks)).toBeNull();
  });

  it("returns null for malformed, mistyped, out-of-bound and oversized payloads, mirroring the Python sender", () => {
    const missing = { ...SCHEDULED_VALID } as Record<string, unknown>;
    delete missing.play_at_ms;
    const valid = scheduledPayload();
    const cases: string[] = [
      "not json",
      "[1,2]",
      "null",
      "7",
      JSON.stringify(missing),
      scheduledPayload({ play_at_ms: true }),
      scheduledPayload({ play_at_ms: 1.5 }),
      scheduledPayload({ play_at_ms: -1 }),
      scheduledPayload({ play_at_ms: 2 ** 53 }),
      '{"segment_seq":3,"frame_index":7,"play_at_ms":1e400,"sample_rate":24000,"samples_per_frame":960}',
      scheduledPayload({ sample_rate: 999 }),
      scheduledPayload({ sample_rate: 384001 }),
      scheduledPayload({ sample_rate: "24000" }),
      scheduledPayload({ samples_per_frame: 0 }),
      scheduledPayload({ samples_per_frame: 24001 }),
      scheduledPayload({ segment_seq: -1 }),
      scheduledPayload({ segment_seq: 2 ** 63 }),
      scheduledPayload({ frame_index: -1 }),
      scheduledPayload({ frame_index: 1.5 }),
      scheduledPayload({ frame_index: 2 ** 63 }),
      scheduledPayload({ extra_key: 1 }),
      scheduledPayload({ received_at_ms: 1, monotonic_ms: 1 }),
      JSON.stringify({
        segmentSeq: 3,
        frameIndex: 7,
        playAtMs: 1790000000120,
        sampleRate: 24000,
        samplesPerFrame: 960,
      }),
      "x".repeat(5000),
      `${valid}${" ".repeat(5000)}`,
      "é".repeat(3000),
      '{"segment_seq":3,"frame_index":3.0,"play_at_ms":1790000000120,"sample_rate":24000,"samples_per_frame":960}',
      '{"segment_seq":3,"frame_index":7,"play_at_ms":1790000000120,"sample_rate":24e3,"samples_per_frame":960}',
      '{"segment_seq":3,"frame_index":7,"play_at_ms":1790000000120.0,"sample_rate":24000,"samples_per_frame":960}',
      '{"segment_seq":9007199254740992,"frame_index":7,"play_at_ms":1790000000120,"sample_rate":24000,"samples_per_frame":960}',
      '{"segment_seq":9007199254740993,"frame_index":7,"play_at_ms":1790000000120,"sample_rate":24000,"samples_per_frame":960}',
      '{"segment_seq":3,"frame_index":9007199254740993,"play_at_ms":1790000000120,"sample_rate":24000,"samples_per_frame":960}',
      '{"segment_seq":3,"frame_index":7,"play_at_ms":9007199254740992,"sample_rate":24000,"samples_per_frame":960}',
    ];
    for (const payload of cases) {
      expect(parsePlaybackScheduledPayload(payload, ...fixedClocks), payload.slice(0, 60)).toBeNull();
    }
    expect(parsePlaybackScheduledPayload(valid, ...fixedClocks)).not.toBeNull();
  });
});

describe("playback scheduled handler", () => {
  it("forwards valid payloads, rejects other callers without advancing ordering, and returns ok", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar", ...fixedClocks);

    await expect(
      handler({ callerIdentity: "someone-else", payload: scheduledPayload() }),
    ).resolves.toBe("reject");
    expect(target.scheduled).toEqual([]);

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toEqual([
      {
        playAtMs: 1790000000120,
        segmentSeq: 3,
        frameIndex: 7,
        sampleRate: 24000,
        samplesPerFrame: 960,
        receivedAtMs: RECEIVED_MS,
        monotonicMs: MONOTONIC_MS,
      },
    ]);
  });

  it("rejects out-of-order schedules without state change, mirroring the Python sequence", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");
    const handle = (segmentSeq: number, frameIndex: number, playAtMs: number) =>
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ segment_seq: segmentSeq, frame_index: frameIndex, play_at_ms: playAtMs }),
      });

    await expect(handle(3, 7, 1000)).resolves.toBe("ok");
    await expect(handle(3, 7, 1040)).resolves.toBe("reject");
    await expect(handle(3, 6, 1080)).resolves.toBe("reject");
    await expect(handle(3, 8, 999)).resolves.toBe("reject");
    await expect(handle(2, 0, 2000)).resolves.toBe("reject");
    await expect(handle(4, 0, 2000)).resolves.toBe("ok");
    expect(target.scheduled.map((e) => [e.segmentSeq, e.frameIndex, e.playAtMs])).toEqual([
      [3, 7, 1000],
      [4, 0, 2000],
    ]);
  });

  it("accepts a past-due schedule unchanged: a late chunk forwards for immediate playback downstream", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar", ...fixedClocks);

    // The receipt clock (1111) is already past play_at_ms (1000): the
    // schedule is forwarded with its original play time, not rejected
    // and not clamped up to the receipt time.
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: 7, play_at_ms: 1000 }),
      }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toEqual([
      {
        playAtMs: 1000,
        segmentSeq: 3,
        frameIndex: 7,
        sampleRate: 24000,
        samplesPerFrame: 960,
        receivedAtMs: RECEIVED_MS,
        monotonicMs: MONOTONIC_MS,
      },
    ]);
    // An equal play time on the next frame still holds ordering
    // (play_at_ms never decreases; equal is not a decrease), so a
    // past-due chunk does not wedge its successors.
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: 8, play_at_ms: 1000 }),
      }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toHaveLength(2);
  });

  it("rejects an exact redelivery of an accepted schedule: the callback fires exactly once", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar", ...fixedClocks);
    const payload = scheduledPayload();

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");
    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("reject");
    expect(target.scheduled).toHaveLength(1);
  });

  it("a parse reject does not advance ordering: the next valid payload is accepted", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");

    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ play_at_ms: 2 ** 53 }),

      }),
    ).resolves.toBe("reject");
    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toHaveLength(1);
  });

  it("oversized schedule values reject without wedging the following valid frame (Python test_oversized_schedule_values_do_not_wedge_sender)", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");
    const handle = (segmentSeq: number, frameIndex: number, playAtMs: number) =>
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ segment_seq: segmentSeq, frame_index: frameIndex, play_at_ms: playAtMs }),
      });

    await expect(handle(3, 7, 1000)).resolves.toBe("ok");
    // 10**40 in raw JSON text, past every JS-safe bound.
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload:
          '{"segment_seq":10000000000000000000000000000000000000,"frame_index":8,"play_at_ms":1040,"sample_rate":24000,"samples_per_frame":960}',
      }),
    ).resolves.toBe("reject");
    await expect(handle(2 ** 63, 8, 1040)).resolves.toBe("reject");
    await expect(handle(3, 8, 2 ** 53)).resolves.toBe("reject");
    await expect(handle(3, 8, 1040)).resolves.toBe("ok");
    expect(target.scheduled.map((e) => [e.segmentSeq, e.frameIndex, e.playAtMs])).toEqual([
      [3, 7, 1000],
      [3, 8, 1040],
    ]);
  });

  it("a throwing callback is caught, returns ok, and still consumes the event (ordering advanced), matching Python", async () => {
    const received: PlaybackScheduledPayload[] = [];
    let calls = 0;
    const target: PlaybackRpcTarget = {
      onPlaybackStarted: () => undefined,
      onPlaybackFinished: () => undefined,
      onPlaybackScheduled: (event) => {
        calls += 1;
        if (calls === 1) {
          throw new Error("sink unavailable");
        }
        received.push(event);
      },
    };
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");

    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: 7, play_at_ms: 1000 }),
      }),
    ).resolves.toBe("ok");
    expect(calls).toBe(1);
    await expect(
      handler({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: 8, play_at_ms: 1040 }),
      }),
    ).resolves.toBe("ok");
    expect(received.map((e) => e.frameIndex)).toEqual([8]);
  });

  it("returns ok and advances ordering when the target has no onPlaybackScheduled", async () => {
    const target: PlaybackRpcTarget = {
      onPlaybackStarted: () => undefined,
      onPlaybackFinished: () => undefined,
    };
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");

    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("reject");
  });

  it("accepts the largest safe integer segment_seq (2**53 - 1) in raw text", () => {
    const payload =
      '{"segment_seq":9007199254740991,"frame_index":7,"play_at_ms":9007199254740991,"sample_rate":24000,"samples_per_frame":960}';
    expect(parsePlaybackScheduledPayload(payload, ...fixedClocks)).toMatchObject({
      segmentSeq: 9007199254740991,
      playAtMs: 9007199254740991,
    });
  });

  it("null invocation data rejects instead of throwing, with no state change", async () => {
    const target = new RecordingTarget();
    const handler = createPlaybackScheduledHandler(target, "lingospeak-avatar");

    await expect(
      handler(null as unknown as Parameters<typeof handler>[0]),
    ).resolves.toBe("reject");
    expect(target.scheduled).toEqual([]);
    await expect(
      handler({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toHaveLength(1);
  });

  it("re-exports MAX_SCHEDULE_PAYLOAD_BYTES from the package entry point", () => {
    expect(INDEX_MAX_SCHEDULE_PAYLOAD_BYTES).toBe(4096);
    expect(INDEX_MAX_SCHEDULE_PAYLOAD_BYTES).toBe(MAX_SCHEDULE_PAYLOAD_BYTES);
  });
});

describe("registerPlaybackRpcHandlers lifecycle", () => {
  class FakeRegisterRoom extends EventEmitter {
    isConnected = false;
    readonly handlers = new Map<string, PlaybackRpcHandler>();
    registerCalls: string[] = [];
    readonly localParticipant = {
      registerRpcMethod: (method: string, handler: PlaybackRpcHandler): void => {
        this.registerCalls.push(method);
        this.handlers.set(method, handler);
      },
      unregisterRpcMethod: (method: string): void => {
        this.handlers.delete(method);
      },
    };
  }

  it("clearing unregisters scheduled, rejects later invokes, and blocks late-connect re-registration", async () => {
    const target = new RecordingTarget();
    const room = new FakeRegisterRoom();
    const clear = registerPlaybackRpcHandlers(
      room as unknown as Room,
      target,
      "lingospeak-avatar",
      true,
    );
    await nextTick();

    const handler = room.handlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(handler).toBeDefined();
    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    expect(target.scheduled).toHaveLength(1);

    clear();
    expect(room.handlers.has(RPC_PLAYBACK_SCHEDULED)).toBe(false);
    await expect(
      handler!({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: 8, play_at_ms: 1790000000160 }),
      }),
    ).resolves.toBe("reject");
    expect(target.scheduled).toHaveLength(1);

    const callsAfterClear = room.registerCalls.length;
    room.isConnected = true;
    room.emit(RoomEvent.ConnectionStateChanged);
    await nextTick();
    expect(room.registerCalls.length).toBe(callsAfterClear);
    expect(room.handlers.has(RPC_PLAYBACK_SCHEDULED)).toBe(false);
  });

  it("a late connect before clearing re-registers the same scheduled handler (ordering survives)", async () => {
    const target = new RecordingTarget();
    const room = new FakeRegisterRoom();
    registerPlaybackRpcHandlers(room as unknown as Room, target, "lingospeak-avatar", true);
    await nextTick();

    room.isConnected = true;
    room.emit(RoomEvent.ConnectionStateChanged);
    await nextTick();

    const handler = room.handlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(handler).toBeDefined();
    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("ok");
    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload: scheduledPayload() }),
    ).resolves.toBe("reject");
    expect(target.scheduled).toHaveLength(1);
  });

  it("an interrupted finish seals its segment against late schedules (Python test_interrupted_finish_seals_segment_against_late_schedule)", async () => {
    const target = new RecordingTarget();
    const room = new FakeRegisterRoom();
    registerPlaybackRpcHandlers(room as unknown as Room, target, "lingospeak-avatar", true);
    await nextTick();

    const schedule = room.handlers.get(RPC_PLAYBACK_SCHEDULED)!;
    const finish = room.handlers.get(RPC_PLAYBACK_FINISHED)!;
    const sendSchedule = (segmentSeq: number, frameIndex: number, playAtMs: number) =>
      schedule({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({
          segment_seq: segmentSeq,
          frame_index: frameIndex,
          play_at_ms: playAtMs,
        }),
      });
    const sendFinish = (interrupted: boolean) =>
      finish({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: 0.28, interrupted }),
      });

    await expect(sendSchedule(3, 7, 1000)).resolves.toBe("ok");
    await expect(sendFinish(false)).resolves.toBe("ok");
    // A normal finish does not seal: the scheduled tail still plays.
    await expect(sendSchedule(3, 8, 1040)).resolves.toBe("ok");
    await expect(sendFinish(true)).resolves.toBe("ok");
    // A schedule for the interrupted segment arriving after the
    // finished event is rejected without advancing state.
    await expect(sendSchedule(3, 9, 1080)).resolves.toBe("reject");
    await expect(sendSchedule(4, 0, 1120)).resolves.toBe("ok");
    expect(target.scheduled.map((e) => [e.playAtMs, e.segmentSeq, e.frameIndex])).toEqual([
      [1000, 3, 7],
      [1040, 3, 8],
      [1120, 4, 0],
    ]);
    expect(target.finished.map((e) => e.interrupted)).toEqual([false, true]);
  });

  it("only an accepted interrupted finish seals: other-caller and malformed finishes leave the segment open", async () => {
    const target = new RecordingTarget();
    const room = new FakeRegisterRoom();
    registerPlaybackRpcHandlers(room as unknown as Room, target, "lingospeak-avatar", true);
    await nextTick();

    const schedule = room.handlers.get(RPC_PLAYBACK_SCHEDULED)!;
    const finish = room.handlers.get(RPC_PLAYBACK_FINISHED)!;
    const sendSchedule = (frameIndex: number, playAtMs: number) =>
      schedule({
        callerIdentity: "lingospeak-avatar",
        payload: scheduledPayload({ frame_index: frameIndex, play_at_ms: playAtMs }),
      });
    const interruptedPayload = JSON.stringify({ playback_position: 0.28, interrupted: true });

    // An interrupted finish before any schedule was accepted seals
    // nothing: there is no last segment to seal.
    await expect(
      finish({ callerIdentity: "lingospeak-avatar", payload: interruptedPayload }),
    ).resolves.toBe("ok");
    await expect(sendSchedule(7, 1000)).resolves.toBe("ok");

    await expect(
      finish({ callerIdentity: "someone-else", payload: interruptedPayload }),
    ).resolves.toBe("reject");
    await expect(sendSchedule(8, 1040)).resolves.toBe("ok");

    await expect(
      finish({
        callerIdentity: "lingospeak-avatar",
        payload: JSON.stringify({ playback_position: "0.28", interrupted: true }),
      }),
    ).resolves.toBe("reject");
    await expect(sendSchedule(9, 1080)).resolves.toBe("ok");

    await expect(
      finish({ callerIdentity: "lingospeak-avatar", payload: interruptedPayload }),
    ).resolves.toBe("ok");
    await expect(sendSchedule(10, 1120)).resolves.toBe("reject");
    expect(target.scheduled.map((e) => e.frameIndex)).toEqual([7, 8, 9]);
  });
});
