/**
 * Wire-protocol proof: the Node 1.11.0 `DataStreamAudioOutput` sender
 * against the mock Python-side receiver (`mock-receiver.ts`), in-process,
 * no server. Expected values below are the Python 1.9.2 literals/hardware
 * contract, asserted independently of the implementation under test.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it } from "vitest";
import { LingospeakAvatarSession } from "../src/avatar-session.js";
import {
  AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
  AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
  AUDIO_STREAM_TOPIC,
  RPC_CLEAR_BUFFER,
  RPC_PLAYBACK_FINISHED,
  RPC_PLAYBACK_SCHEDULED,
  RPC_PLAYBACK_STARTED,
  RPC_SET_STATE,
} from "../src/constants.js";
import { FakeRoom, concatChunks, nextTick } from "./mock-receiver.js";

const DESTINATION = "hosted-render-publisher";

// @livekit/agents 1.11.0 AudioOutput construction throws until the logger
// is initialized; tests initialize it silently (upstream's own tests mock
// the logger module instead — same isolation, real API).
initializeLogger({ pretty: false, level: "silent" });

// SDK playback events (`dist/voice/io.js` in @livekit/agents 1.11.0:
// EVENT_PLAYBACK_STARTED = "playbackStarted",
// EVENT_PLAYBACK_FINISHED = "playbackFinished").
const PLAYBACK_STARTED = "playbackStarted";
const PLAYBACK_FINISHED = "playbackFinished";

interface FinishedEvent {
  playbackPosition: number;
  interrupted: boolean;
  synchronizedTranscript?: string;
}

function resetSdkRpcStatics(): void {
  // Upstream's own datastream_io tests reset the same process-wide statics:
  // handler registration is once-per-process, keyed by caller identity.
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

function frame(sampleRate: number, channels: number, samples: number, fill: number): AudioFrame {
  return new AudioFrame(
    new Int16Array(samples * channels).fill(fill),
    sampleRate,
    channels,
    samples,
  );
}

function makeOutput(room: FakeRoom, opts: { waitPlaybackStart?: boolean } = {}) {
  const output = new DataStreamAudioOutput({
    room: room as unknown as Room,
    destinationIdentity: DESTINATION,
    waitPlaybackStart: opts.waitPlaybackStart,
  });
  const started: unknown[] = [];
  const finished: FinishedEvent[] = [];
  output.on(PLAYBACK_STARTED, (ev: unknown) => started.push(ev));
  output.on(PLAYBACK_FINISHED, (ev: FinishedEvent) => finished.push(ev));
  return { output, started, finished };
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("wire constants", () => {
  it("are byte-identical to the Python 1.9.2 constants", () => {
    expect(AUDIO_STREAM_TOPIC).toBe("lk.audio_stream");
    expect(RPC_CLEAR_BUFFER).toBe("lk.clear_buffer");
    expect(RPC_PLAYBACK_STARTED).toBe("lk.playback_started");
    expect(RPC_PLAYBACK_FINISHED).toBe("lk.playback_finished");
    expect(RPC_PLAYBACK_SCHEDULED).toBe("lingospeak.playback_scheduled");
    expect(RPC_SET_STATE).toBe("lingospeak.set_state");
    expect(AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE).toBe("sample_rate");
    expect(AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE).toBe("num_channels");
  });
});

describe("DataStreamAudioOutput -> mock receiver", () => {
  it("frames captured audio into one stream segment with contract attributes", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output } = makeOutput(room);

    const f1 = frame(48000, 1, 480, 111);
    const f2 = frame(48000, 1, 480, 222);
    await output.captureFrame(f1);
    await output.captureFrame(f2);
    output.flush();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    const segment = room.receiver.segments[0]!;
    expect(segment.topic).toBe("lk.audio_stream");
    expect(segment.destinationIdentities).toEqual([DESTINATION]);
    expect(segment.name.startsWith("AUDIO_")).toBe(true);
    expect(segment.attributes).toEqual({
      sample_rate: "48000",
      num_channels: "1",
    });
    expect(concatChunks(segment.chunks)).toEqual(
      concatChunks([
        new Uint8Array(f1.data.buffer),
        new Uint8Array(f2.data.buffer),
      ]),
    );
  });

  it("flush closes the segment; the next capture opens a new one with its own attributes", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output } = makeOutput(room);

    await output.captureFrame(frame(48000, 1, 480, 1));
    output.flush();
    await nextTick();
    await output.captureFrame(frame(24000, 2, 240, 2));
    output.flush();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(2);
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "48000",
      num_channels: "1",
    });
    expect(room.receiver.segments[1]!.attributes).toEqual({
      sample_rate: "24000",
      num_channels: "2",
    });
    expect(room.receiver.segments[0]!.name).not.toBe(room.receiver.segments[1]!.name);
  });

  it("emits playbackStarted eagerly by default, and only on the RPC when waitPlaybackStart is set", async () => {
    const eagerRoom = new FakeRoom(DESTINATION);
    const eager = makeOutput(eagerRoom);
    await eager.output.captureFrame(frame(48000, 1, 480, 1));
    expect(eager.started).toHaveLength(1);

    resetSdkRpcStatics();
    const waitedRoom = new FakeRoom(DESTINATION);
    const waited = makeOutput(waitedRoom, { waitPlaybackStart: true });
    await waited.output.captureFrame(frame(48000, 1, 480, 1));
    await nextTick();
    expect(waited.started).toHaveLength(0);

    await expect(waitedRoom.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    expect(waited.started).toHaveLength(1);
  });

  it("delivers snake_case lk.playback_finished payloads and rejects other callers", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output, finished } = makeOutput(room, { waitPlaybackStart: true });

    await output.captureFrame(frame(48000, 1, 480, 1));
    output.flush();
    await nextTick();

    await expect(
      room.receiver.notifyPlaybackFinished(1.5, false, "hello"),
    ).resolves.toBe("ok");
    expect(finished).toEqual([
      { playbackPosition: 1.5, interrupted: false, synchronizedTranscript: "hello" },
    ]);

    // A different caller identity is not routed to this output's handler.
    await expect(
      room.receiver.invokeSenderRpc(
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: 0, interrupted: true }),
        "someone-else",
      ),
    ).resolves.toBe("reject");
    expect(finished).toHaveLength(1);
  });

  it("clearBuffer emits lk.clear_buffer, the receiver discards the open segment, and the SDK synthesizes nothing on success", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output, finished } = makeOutput(room);

    await output.captureFrame(frame(48000, 1, 480, 7));
    output.clearBuffer();
    await nextTick();

    expect(room.rpcCalls).toEqual([
      { destinationIdentity: DESTINATION, method: "lk.clear_buffer", payload: "" },
    ]);
    expect(room.receiver.clearCount).toBe(1);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.openWriter).toBeNull();
    expect(room.receiver.segments).toHaveLength(0);
    expect(finished).toHaveLength(0);

    // Actual SDK behavior: clearBuffer does not close the stream writer.
    // Frames captured next still land in the discarded stream (the Python
    // receiver drops post-clear data for the cleared reader) until flush()
    // closes it; only the capture after that flush opens a fresh segment.
    await output.captureFrame(frame(48000, 1, 480, 9));
    output.flush();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(0);

    const fresh = frame(48000, 1, 480, 11);
    await output.captureFrame(fresh);
    output.flush();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.data.buffer),
    );
  });

  it("clearBuffer synthesizes interrupted playbackFinished segments when the RPC fails (actual SDK behavior)", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output, finished } = makeOutput(room);

    await output.captureFrame(frame(48000, 1, 480, 3));
    output.flush();
    await nextTick();
    expect(finished).toHaveLength(0);

    room.failClearBuffer = true;
    output.clearBuffer();
    await nextTick();

    expect(room.rpcCalls).toEqual([
      { destinationIdentity: DESTINATION, method: "lk.clear_buffer", payload: "" },
    ]);
    // @livekit/agents 1.11.0 datastream_io.js clearBuffer().catch: emits one
    // interrupted finish per captured-but-unfinished segment.
    expect(finished).toEqual([
      { playbackPosition: 0, interrupted: true, synchronizedTranscript: undefined },
    ]);
    await expect(output.waitForPlayout()).resolves.toMatchObject({
      playbackPosition: 0,
      interrupted: true,
    });
  });

  it("session clear() sends exactly one lk.clear_buffer and the next pushed segment arrives intact (flush-after-clear)", async () => {
    const room = new FakeRoom(DESTINATION);
    class FakeAgentSession extends EventEmitter {
      _started = false;
      output: { audio: unknown } = { audio: null };
    }
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession({
      destinationIdentity: DESTINATION,
    });
    await session.start(
      agent as unknown as AgentSession,
      room as unknown as Room,
    );

    const discarded = new Int16Array(6400).fill(7);
    await session.pushPcm(discarded, 16000);
    await nextTick();
    await session.clear();

    expect(room.receiver.openWriter).toBeNull();
    expect(room.rpcCalls).toEqual([
      { destinationIdentity: DESTINATION, method: "lk.clear_buffer", payload: "" },
    ]);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(0);

    const fresh = new Int16Array(6400).fill(9);
    await session.pushPcm(fresh, 16000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );
    expect(room.receiver.segments[0]!.attributes).toEqual({
      sample_rate: "16000",
      num_channels: "1",
    });
    await session.aclose();
  });

  it("clearBuffer before the output starts is a no-op (no RPC sent)", async () => {
    const room = new FakeRoom(DESTINATION);
    const { output } = makeOutput(room);

    output.clearBuffer();
    await nextTick();

    expect(room.rpcCalls).toHaveLength(0);
  });
});
