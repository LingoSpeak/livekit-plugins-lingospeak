/**
 * Pure-logic tests for the playback RPC handlers factored out in
 * `src/playback-rpc.ts`: payload parsing, caller filtering, and the
 * per-room/per-output binding that makes same-process rejoin work
 * (each join creates handlers bound to that join's output, so a later
 * room never dispatches to an earlier output).
 */
import type { PlaybackFinishedEvent } from "@livekit/agents";
import { describe, expect, it } from "vitest";
import {
  MAX_PLAYBACK_POSITION_SECONDS,
  MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH,
  createPlaybackFinishedHandler,
  createPlaybackStartedHandler,
  parsePlaybackFinishedPayload,
  type PlaybackFinishedPayload,
  type PlaybackRpcHandler,
  type PlaybackRpcTarget,
} from "../src/playback-rpc.js";

class RecordingTarget implements PlaybackRpcTarget {
  readonly startedAt: number[] = [];
  readonly finished: PlaybackFinishedPayload[] = [];

  onPlaybackStarted(createdAt: number): void {
    this.startedAt.push(createdAt);
  }

  onPlaybackFinished(options: PlaybackFinishedEvent): void {
    this.finished.push({ ...options } as PlaybackFinishedPayload);
  }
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
