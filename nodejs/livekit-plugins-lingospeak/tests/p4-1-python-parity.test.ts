/**
 * P4.1 parity-audit additions (issue 69): Python P1.1-P1.3 cases that the
 * Node stack (PRs 59/62/64/68) did not already cover, mapped one-to-one
 * onto the Node sender surface. Test-only file; no product code changes.
 *
 * Python sources (livekit-plugins-lingospeak, origin/main):
 * - test_pcm.py::test_push_pcm_rejects_non_integer_rates,
 *   test_push_pcm_rejects_bad_inputs_without_opening_a_segment,
 *   test_create_audio_output_rejects_a_non_integer_rate,
 *   test_mid_segment_rate_change_is_rejected_across_segments_allowed,
 *   test_session_and_worker_delegates_require_a_started_avatar
 * - test_interruption.py::test_normal_segment_events_and_position
 * - test_wire_contract.py::test_agents_output_addresses_only_the_avatar_identity,
 *   test_runner_aclose_without_start_completes_cleanly
 *
 * Adaptations follow the P4.1 readiness plan: sender-side parity only
 * (no resample/downmix, no generator stats), `playbackStarted` and
 * `playbackFinished` are forwarded on the session as well as the audio
 * output, `clear()` is void with heard-ms via
 * playbackFinished/lastHeardMs, and rate validation for
 * `create_audio_output` moves to the constructor.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it } from "vitest";
import { LingospeakAvatarSession } from "../src/avatar-session.js";
import { FakeRoom, concatChunks, nextTick } from "./mock-receiver.js";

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

function asAgentSession(agent: FakeAgentSession): AgentSession {
  return agent as unknown as AgentSession;
}

function asRoom(room: FakeRoom): Room {
  return room as unknown as Room;
}

async function makeStarted() {
  const room = new FakeRoom("lingospeak-avatar");
  const agent = new FakeAgentSession();
  const session = new LingospeakAvatarSession();
  await session.start(asAgentSession(agent), asRoom(room));
  return { room, agent, session };
}

function int16Bytes(samples: Int16Array): Uint8Array {
  return new Uint8Array(
    samples.buffer.slice(samples.byteOffset, samples.byteOffset + samples.byteLength),
  );
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("lifecycle parity", () => {
  it("aclose() without start() completes cleanly, twice (Python test_runner_aclose_without_start_completes_cleanly)", async () => {
    const session = new LingospeakAvatarSession();
    await expect(session.aclose()).resolves.toBeUndefined();
    await expect(session.aclose()).resolves.toBeUndefined();
    expect(session.audioOutput).toBeNull();
  });

  it("pushPcm/flushSegment/clear after aclose() reject not-started (Python delegate-requires-started lifecycle)", async () => {
    const { session } = await makeStarted();
    await session.pushPcm(new Int16Array(160).fill(3), 16000);
    await session.aclose();

    expect(session.audioOutput).toBeNull();
    await expect(session.pushPcm(new Int16Array([1]), 16000)).rejects.toThrow(
      /not started: call start\(\) before pushPcm/,
    );
    await expect(session.flushSegment()).rejects.toThrow(
      /not started: call start\(\) before flushSegment/,
    );
    expect(() => session.clear()).toThrow(/not started: call start\(\) before clear/);
  });
});

describe("validation parity", () => {
  it("constructor rejects string/boolean/NaN/negative/null sampleRate options (Python test_create_audio_output_rejects_a_non_integer_rate)", () => {
    for (const sampleRate of ["24000", true, Number.NaN, -1, null, Infinity]) {
      expect(
        () => new LingospeakAvatarSession({ sampleRate: sampleRate as number }),
        `sampleRate=${String(sampleRate)}`,
      ).toThrow(/sampleRate/);
    }
  });

  it("pushPcm rejects boolean/non-number rates, non-buffer samples and non-integer channel counts, opening no segment (Python test_push_pcm_rejects_non_integer_rates + test_push_pcm_rejects_bad_inputs_without_opening_a_segment)", async () => {
    const { room, session } = await makeStarted();
    const valid = new Int16Array([100, -200, 300]);

    for (const rate of [true, null, -16000]) {
      await expect(session.pushPcm(valid, rate as unknown as number)).rejects.toThrow(
        /sampleRate/,
      );
    }
    for (const samples of [null, undefined, [1, 2, 3], { samples: [1] }]) {
      await expect(
        session.pushPcm(samples as unknown as Uint8Array, 16000),
      ).rejects.toThrow(TypeError);
      await expect(
        session.pushPcm(samples as unknown as Uint8Array, 16000),
      ).rejects.toThrow(/pushPcm samples/);
    }
    for (const numChannels of [1.5, "2", true]) {
      await expect(
        session.pushPcm(valid, 16000, {
          numChannels: numChannels as unknown as number,
        }),
      ).rejects.toThrow(/numChannels/);
    }
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);
    expect(room.receiver.openWriter).toBeNull();

    // The rejections did not poison segment state: a valid push opens
    // the first segment with exactly its own bytes.
    await session.pushPcm(valid, 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(int16Bytes(valid));
    await session.aclose();
  });

  it("mid-segment channel-count change rejects, captures nothing, and is allowed after flush (parallel of Python test_mid_segment_rate_change_is_rejected_across_segments_allowed)", async () => {
    const { room, session } = await makeStarted();
    const mono = new Int16Array([1111, -2222]);
    await session.pushPcm(mono, 16000, { numChannels: 1 });

    await expect(
      session.pushPcm(new Int16Array([3333, 4444]), 16000, { numChannels: 2 }),
    ).rejects.toThrow(/numChannels must stay constant within a segment/);
    await expect(
      session.pushPcm(new Int16Array([3333, 4444]), 16000, { numChannels: 2 }),
    ).rejects.toThrow(/flushSegment\(\)/);

    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(int16Bytes(mono));

    const stereo = new Int16Array([5000, -5000, 6000, -6000]);
    await session.pushPcm(stereo, 16000, { numChannels: 2 });
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(2);
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "2",
    });
    expect(concatChunks(room.receiver.segments[1]!.chunks)).toEqual(int16Bytes(stereo));
    await session.aclose();
  });
});

describe("addressing parity", () => {
  it("createAudioOutput before start addresses only the configured destination (Python test_agents_output_addresses_only_the_avatar_identity)", async () => {
    const room = new FakeRoom("my-avatar");
    const session = new LingospeakAvatarSession({
      destinationIdentity: "my-avatar",
      sampleRate: 24000,
    });
    const output = session.createAudioOutput(asRoom(room)) as unknown as {
      destinationIdentity: string;
      sampleRate?: number;
    };
    expect(output.destinationIdentity).toBe("my-avatar");
    expect(output.sampleRate).toBe(24000);

    const sender = session.createAudioOutput(asRoom(room));
    await sender.captureFrame(new AudioFrame(new Int16Array(240).fill(9), 24000, 1, 240));
    sender.flush();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(room.receiver.segments[0]!.destinationIdentities).toEqual(["my-avatar"]);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "24000",
      num_channels: "1",
    });
  });
});

describe("normal-segment event parity", () => {
  it("started/finished pairs in order with exact positions per segment; clear after finish sends no RPC (Python test_normal_segment_events_and_position)", async () => {
    const { room, session } = await makeStarted();
    const events: Array<{ type: string; position?: number; interrupted?: boolean }> = [];
    session.audioOutput!.on("playbackStarted", () => events.push({ type: "started" }));
    session.audioOutput!.on(
      "playbackFinished",
      (ev: { playbackPosition: number; interrupted: boolean }) =>
        events.push({
          type: "finished",
          position: ev.playbackPosition,
          interrupted: ev.interrupted,
        }),
    );

    // Segment 1: 0.4 s at 16 kHz, normal finish.
    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.flushSegment();
    await nextTick();
    await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.4, false)).resolves.toBe("ok");
    expect(events.map((e) => e.type)).toEqual(["started", "finished"]);
    expect(events[1]!.position).toBeCloseTo(0.4, 10);
    expect(events[1]!.interrupted).toBe(false);
    expect(session.lastHeardMs).toBe(400);

    // Segment 2 starts its accounting from its own finish, not segment 1.
    await session.pushPcm(new Int16Array(3200).fill(9), 16000);
    await session.flushSegment();
    await nextTick();
    await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.2, false)).resolves.toBe("ok");
    expect(events.map((e) => e.type)).toEqual([
      "started",
      "finished",
      "started",
      "finished",
    ]);
    expect(events[3]!.position).toBeCloseTo(0.2, 10);
    expect(events[3]!.interrupted).toBe(false);
    expect(session.lastHeardMs).toBe(200);
    expect(room.rpcCalls).toEqual([]);

    // No segment is active now: clear() is a no-op (no RPC, heard-ms kept).
    await session.clear();
    expect(room.rpcCalls).toEqual([]);
    expect(session.lastHeardMs).toBe(200);
    await session.aclose();
  });
});
