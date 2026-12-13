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

  it("defaults invalid JSON and wrong-typed fields like the SDK parser", () => {
    const defaults = {
      playbackPosition: 0,
      interrupted: false,
      synchronizedTranscript: undefined,
      receivedAtMs: RECEIVED_MS,
      monotonicMs: MONOTONIC_MS,
    };
    expect(parsePlaybackFinishedPayload("not json", ...fixedClocks)).toEqual(defaults);
    expect(parsePlaybackFinishedPayload("", ...fixedClocks)).toEqual(defaults);
    expect(parsePlaybackFinishedPayload("null", ...fixedClocks)).toEqual(defaults);
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: "1.2",
          interrupted: "yes",
          synchronized_transcript: 42,
        }),
        ...fixedClocks,
      ),
    ).toEqual(defaults);
  });

  it("prefers worker-stamped wire timestamps over local receipt clocks", () => {
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: 1,
          interrupted: false,
          received_at_ms: 999000,
          monotonic_ms: 888000,
        }),
        ...fixedClocks,
      ),
    ).toMatchObject({ receivedAtMs: 999000, monotonicMs: 888000 });
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: 1,
          interrupted: false,
          receivedAtMs: 777000,
          monotonicMs: 666000,
        }),
        ...fixedClocks,
      ),
    ).toMatchObject({ receivedAtMs: 777000, monotonicMs: 666000 });
  });

  it("falls back to local clocks for wrong-typed wire timestamps", () => {
    expect(
      parsePlaybackFinishedPayload(
        JSON.stringify({
          playback_position: 1,
          interrupted: false,
          received_at_ms: "soon",
          monotonic_ms: null,
        }),
        ...fixedClocks,
      ),
    ).toMatchObject({ receivedAtMs: RECEIVED_MS, monotonicMs: MONOTONIC_MS });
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
