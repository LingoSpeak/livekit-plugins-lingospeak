/**
 * `LingospeakAvatarSession` wiring against fakes for the two surfaces the
 * base class touches: a minimal `AgentSession` (`output.audio`, `_started`,
 * emitter) and `FakeRoom`. Participant *removal* on `aclose()` is base-class
 * behavior that only runs inside a LiveKit job context (server API call);
 * outside one, `super.aclose()` rolls back listener/registration state,
 * which is what these tests assert — no removal call is faked.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession, AgentState, UserState } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it } from "vitest";
import {
  DEFAULT_DESTINATION_IDENTITY,
  LingospeakAvatarSession,
} from "../src/avatar-session.js";
import { RPC_PLAYBACK_FINISHED, RPC_PLAYBACK_SCHEDULED } from "../src/constants.js";
import type { PlaybackScheduledPayload } from "../src/playback-rpc.js";
import { FakeRoom, concatChunks, nextTick } from "./mock-receiver.js";

initializeLogger({ pretty: false, level: "silent" });

// AgentSessionEventTypes values in @livekit/agents 1.11.0.
const CONVERSATION_ITEM_ADDED = "conversation_item_added";
const USER_STATE_CHANGED = "user_state_changed";
const AGENT_STATE_CHANGED = "agent_state_changed";

class FakeAgentSession extends EventEmitter {
  _started = false;
  output: { audio: unknown } = { audio: null };
  userState: UserState = "listening";
  agentState: AgentState = "initializing";

  emitUserState(newState: UserState): void {
    const oldState = this.userState;
    this.userState = newState;
    this.emit(USER_STATE_CHANGED, {
      type: USER_STATE_CHANGED,
      oldState,
      newState,
      createdAt: Date.now(),
    });
  }

  emitAgentState(newState: AgentState): void {
    const oldState = this.agentState;
    this.agentState = newState;
    this.emit(AGENT_STATE_CHANGED, {
      type: AGENT_STATE_CHANGED,
      oldState,
      newState,
      createdAt: Date.now(),
    });
  }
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

function asAgentSession(fake: FakeAgentSession): AgentSession {
  return fake as unknown as AgentSession;
}

function asRoom(fake: FakeRoom): Room {
  return fake as unknown as Room;
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("LingospeakAvatarSession", () => {
  it("defaults destinationIdentity to lingospeak-avatar and provider to lingospeak", () => {
    const session = new LingospeakAvatarSession();
    expect(DEFAULT_DESTINATION_IDENTITY).toBe("lingospeak-avatar");
    expect(session.avatarIdentity).toBe("lingospeak-avatar");
    expect(session.provider).toBe("lingospeak");
    expect(session.audioOutput).toBeNull();
  });

  it("start() wires agentSession.output.audio to a DataStreamAudioOutput for the configured destination", async () => {
    const room = new FakeRoom("lingospeak-avatar");
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));

    expect(agent.output.audio).toBeInstanceOf(DataStreamAudioOutput);
    expect(session.audioOutput).toBe(agent.output.audio);
    const output = agent.output.audio as unknown as {
      destinationIdentity: string;
      waitPlaybackStart: boolean;
      captureFrame: DataStreamAudioOutput["captureFrame"];
      flush: () => void;
    };
    expect(output.destinationIdentity).toBe("lingospeak-avatar");
    expect(output.waitPlaybackStart).toBe(true);

    // Frames through the wired output reach the mock receiver addressed
    // to the default destination.
    await output.captureFrame(new AudioFrame(new Int16Array(480).fill(5), 48000, 1, 480));
    output.flush();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(room.receiver.segments[0]!.destinationIdentities).toEqual([
      "lingospeak-avatar",
    ]);
  });

  it("honors destinationIdentity / waitPlaybackStart / sampleRate options", async () => {
    // An explicit non-default identity wins over the lingospeak-avatar default.
    const room = new FakeRoom("hosted-render-publisher");
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession({
      destinationIdentity: "hosted-render-publisher",
      waitPlaybackStart: false,
      sampleRate: 24000,
    });
    expect(session.avatarIdentity).toBe("hosted-render-publisher");

    await session.start(asAgentSession(agent), asRoom(room));

    const output = agent.output.audio as unknown as {
      destinationIdentity: string;
      waitPlaybackStart: boolean;
      sampleRate?: number;
    };
    expect(output.destinationIdentity).toBe("hosted-render-publisher");
    expect(output.waitPlaybackStart).toBe(false);
    expect(output.sampleRate).toBe(24000);
  });

  it("start() may only be called once", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    await expect(session.start(asAgentSession(agent), asRoom(room))).rejects.toThrow(
      "may only be called once",
    );
  });

  it("waitForJoin resolves when the destination participant has a video track publication", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    await expect(session.waitForJoin({ timeout: 1000 })).resolves.toBeUndefined();
  });

  it("waitForJoin times out when the destination publishes no video track", async () => {
    const room = new FakeRoom();
    room.remoteParticipants.get("lingospeak-avatar")!.trackPublications.clear();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    const error = await session.waitForJoin({ timeout: 150 }).then(
      () => null,
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(Error);
    const message = (error as Error).message;
    expect(message).toContain("timed out waiting for avatar participant");
    expect(message).toContain("check destinationIdentity against the publisher");
    expect(message).toContain("configured: lingospeak-avatar");
    expect(message).toContain("Python worker publishes as lingospeak-avatar");
    expect(message).toContain("override it (e.g. hosted-render-publisher)");
    await session.aclose();
  });

  it("waitForJoin timeout hint names an explicitly configured destinationIdentity", async () => {
    const room = new FakeRoom("hosted-render-publisher");
    room.remoteParticipants.get("hosted-render-publisher")!.trackPublications.clear();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession({
      destinationIdentity: "hosted-render-publisher",
    });

    await session.start(asAgentSession(agent), asRoom(room));
    const error = await session.waitForJoin({ timeout: 150 }).then(
      () => null,
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(Error);
    const message = (error as Error).message;
    expect(message).toContain("configured: hosted-render-publisher");
    expect(message).toContain("Python worker publishes as lingospeak-avatar");
    await session.aclose();
  });

  it("aclose() detaches the wired output and removes base listener registration state", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    expect(agent.listenerCount(CONVERSATION_ITEM_ADDED)).toBe(1);
    expect(agent.output.audio).not.toBeNull();

    await session.aclose();

    expect(agent.listenerCount(CONVERSATION_ITEM_ADDED)).toBe(0);
    expect(agent.output.audio).toBeNull();
    expect(session.audioOutput).toBeNull();

    // Idempotent: a second aclose resolves and changes nothing.
    await expect(session.aclose()).resolves.toBeUndefined();
    expect(agent.output.audio).toBeNull();
  });

  it("aclose() removes the user/agent state listeners wired by start()", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    expect(agent.listenerCount(USER_STATE_CHANGED)).toBe(1);
    expect(agent.listenerCount(AGENT_STATE_CHANGED)).toBe(1);

    await session.aclose();

    expect(agent.listenerCount(USER_STATE_CHANGED)).toBe(0);
    expect(agent.listenerCount(AGENT_STATE_CHANGED)).toBe(0);
    agent.emitUserState("speaking");
    await nextTick();
    expect(room.rpcCalls).toEqual([]);
  });

  it("aclose() leaves a replacement output installed by user code untouched", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    const replacement = { sentinel: true };
    agent.output.audio = replacement;

    await session.aclose();

    expect(agent.output.audio).toBe(replacement);
    expect(session.audioOutput).toBeNull();
  });

  it("same-process rejoin: second and third sessions on new rooms receive playback RPCs", async () => {
    // No resetSdkRpcStatics() between joins: the first join sets the
    // SDK's process-global registration flags, which is exactly the
    // @livekit/agents 1.11.0 rejoin defect (second room never calls
    // registerRpcMethod). Each join uses a new room and a new session,
    // like a disconnect + rejoin in one Node process.
    for (let join = 1; join <= 3; join++) {
      const room = new FakeRoom("lingospeak-avatar");
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();

      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput;
      expect(output).not.toBeNull();
      const events: string[] = [];
      output!.on("playbackStarted", () => events.push("started"));
      output!.on(
        "playbackFinished",
        (ev: { playbackPosition: number; interrupted: boolean }) =>
          events.push(`finished:${ev.playbackPosition}:${ev.interrupted}`),
      );

      // 21 x 40 ms frames = 0.84 s pushed, so the 0.8 s finished
      // position below is inside the pushed-duration bound.
      for (let i = 0; i < 21; i++) {
        await output!.captureFrame(
          new AudioFrame(new Int16Array(1920).fill(5), 48000, 1, 1920),
        );
      }
      output!.flush();
      await nextTick();

      await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
      await expect(room.receiver.notifyPlaybackFinished(0.8, false)).resolves.toBe("ok");
      expect(events).toEqual(["started", "finished:0.8:false"]);

      const sdk = DataStreamAudioOutput as unknown as {
        _playbackFinishedRpcRegistered: boolean;
        _playbackStartedRpcRegistered: boolean;
      };
      expect(sdk._playbackFinishedRpcRegistered).toBe(true);
      expect(sdk._playbackStartedRpcRegistered).toBe(true);

      await session.aclose();
    }
  });

  it("clear() before start() throws /not started/ and lastHeardMs starts at 0", () => {
    const session = new LingospeakAvatarSession();
    expect(session.lastHeardMs).toBe(0);
    expect(() => session.clear()).toThrow(/not started/);
  });

  it("idle clear() twice sends no RPCs and does not throw", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.clear();
    await session.clear();

    expect(room.rpcCalls).toEqual([]);
    expect(session.lastHeardMs).toBe(0);
    await session.aclose();
  });

  it("open-segment clear() sends one lk.clear_buffer, heard ms arrives via playbackFinished, next segment arrives intact", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const output = session.audioOutput!;
    const events: Array<{
      type: string;
      playbackPosition?: number;
      interrupted?: boolean;
    }> = [];
    output.on("playbackStarted", () => events.push({ type: "started" }));
    output.on(
      "playbackFinished",
      (ev: { playbackPosition: number; interrupted: boolean }) =>
        events.push({
          type: "finished",
          playbackPosition: ev.playbackPosition,
          interrupted: ev.interrupted,
        }),
    );

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();

    await session.clear();
    expect(session.lastHeardMs).toBe(0);
    expect(room.receiver.openWriter).toBeNull();

    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(0);
    expect(events).toEqual([]);

    await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.12, true)).resolves.toBe("ok");
    expect(events).toEqual([
      { type: "started" },
      { type: "finished", playbackPosition: 0.12, interrupted: true },
    ]);
    expect(session.lastHeardMs).toBe(120);

    const fresh = new Int16Array(6400).fill(9);
    await session.pushPcm(fresh, 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );

    await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.4, false)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(400);
    await session.aclose();
  });

  it("clear() after flushSegment interrupts the flushed segment without leaking into the next", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(room.rpcCalls).toEqual([]);

    await session.clear();
    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);

    await expect(room.receiver.notifyPlaybackFinished(0.12, true)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(120);

    const fresh = new Int16Array(1600).fill(9);
    await session.pushPcm(fresh, 8000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(2);
    expect(concatChunks(room.receiver.segments[1]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );

    await expect(room.receiver.notifyPlaybackFinished(0.2, false)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(200);

    await session.clear();
    expect(room.rpcCalls).toHaveLength(1);
    await session.aclose();
  });

  it("forwards playback events on the session itself (G2)", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    const seen: Array<{
      type: string;
      playbackPosition?: number;
      interrupted?: boolean;
    }> = [];
    const emitter = session as unknown as EventEmitter;
    emitter.on("playbackStarted", () => seen.push({ type: "started" }));
    emitter.on(
      "playbackFinished",
      (ev: { playbackPosition: number; interrupted: boolean }) =>
        seen.push({
          type: "finished",
          playbackPosition: ev.playbackPosition,
          interrupted: ev.interrupted,
        }),
    );

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.flushSegment();
    await expect(room.receiver.notifyPlaybackStarted()).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.4, false)).resolves.toBe("ok");

    expect(seen[0]).toEqual({ type: "started" });
    expect(seen[1]).toMatchObject({ type: "finished", interrupted: false });
    expect(seen[1]!.playbackPosition).toBeCloseTo(0.4);
    expect(session.lastHeardMs).toBe(400);
    await session.aclose();
  });

  it("clear() before any started notification emits no playbackFinished by itself and leaves lastHeardMs unchanged", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const finished: unknown[] = [];
    session.audioOutput!.on("playbackFinished", (ev: unknown) => finished.push(ev));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();
    await session.clear();

    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);
    expect(finished).toEqual([]);
    expect(session.lastHeardMs).toBe(0);
    await session.aclose();
  });

  it("await clear() resolves after the discarded writer closes, so a direct captureFrame opens a fresh segment", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();
    await session.clear();
    expect(room.receiver.openWriter).toBeNull();
    expect(room.receiver.segments).toHaveLength(0);

    const fresh = new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640);
    await session.audioOutput!.captureFrame(fresh);
    session.audioOutput!.flush();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.data.buffer),
    );
    await session.aclose();
  });

  it("clear() waits for the first writer close and never calls close() a second time", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();

    const writer = room.receiver.openWriter!;
    const originalClose = writer.close.bind(writer);
    let closeCalls = 0;
    const { promise: gate, resolve: releaseClose } = Promise.withResolvers<void>();
    writer.close = async () => {
      closeCalls += 1;
      if (closeCalls > 1) {
        throw new Error("second close rejected fast");
      }
      await gate;
      await originalClose();
    };

    let cleared = false;
    const clearing = session.clear().then(() => {
      cleared = true;
    });
    await nextTick();
    expect(cleared).toBe(false);
    releaseClose();
    await clearing;

    expect(cleared).toBe(true);
    expect(closeCalls).toBe(1);
    expect(room.receiver.openWriter).toBeNull();

    const fresh = new Int16Array(640).fill(9);
    await session.pushPcm(fresh, 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );
    await session.aclose();
  });

  it("clear() with only a held carry byte drops the carry and sends no RPC", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Uint8Array([0x01]), 16000);
    await session.clear();
    expect(room.rpcCalls).toEqual([]);

    await session.pushPcm(new Uint8Array([0x02, 0x03, 0x04]), 16000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array([0x02, 0x03]),
    );
    await session.aclose();
  });

  it("a late interrupted finish for a cleared segment does not clobber the next segment", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.clear();

    const fresh = new Int16Array(6400).fill(9);
    await session.pushPcm(fresh, 16000);

    await expect(room.receiver.notifyPlaybackFinished(0.12, true)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(120);

    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );
    await session.aclose();
  });

  it("clear() racing an in-flight first framework frame waits for it, then interrupts", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const output = session.audioOutput!;

    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    const originalStreamBytes = room.localParticipant.streamBytes.bind(
      room.localParticipant,
    );
    room.localParticipant.streamBytes = async (opts) => {
      await gate;
      return originalStreamBytes(opts);
    };

    const capturing = output.captureFrame(
      new AudioFrame(new Int16Array(640).fill(7), 16000, 1, 640),
    );
    const clearing = session.clear();
    await nextTick();
    expect(room.rpcCalls).toEqual([]);

    release();
    await capturing;
    await clearing;

    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(0);
    await session.aclose();
  });

  it("clear() racing an in-flight mid-segment framework frame waits for it, then interrupts", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const output = session.audioOutput!;

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();

    const writer = room.receiver.openWriter!;
    const originalWrite = writer.write.bind(writer);
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    writer.write = async (chunk) => {
      await gate;
      return originalWrite(chunk);
    };

    const capturing = output.captureFrame(
      new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640),
    );
    const clearing = session.clear();
    await nextTick();
    expect(room.rpcCalls).toEqual([]);

    release();
    await capturing;
    await clearing;

    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);
    expect(room.receiver.clearedOpenSegments).toBe(1);
    expect(room.receiver.segments).toHaveLength(0);
    await session.aclose();
  });

  it("playbackFinished on a standalone createAudioOutput output does not update lastHeardMs", async () => {
    const room = new FakeRoom();
    const session = new LingospeakAvatarSession();
    const output = session.createAudioOutput(asRoom(room));
    const finished: unknown[] = [];
    output.on("playbackFinished", (ev: unknown) => finished.push(ev));

    await output.captureFrame(new AudioFrame(new Int16Array(480).fill(5), 48000, 1, 480));
    output.flush();
    await nextTick();

    await expect(room.receiver.notifyPlaybackFinished(0.01, false)).resolves.toBe("ok");
    expect(finished).toHaveLength(1);
    expect(session.lastHeardMs).toBe(0);
  });

  it("clear() still flushes and preserves the error when clearBuffer throws synchronously", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const output = session.audioOutput!;

    const pushed = new Int16Array(6400).fill(7);
    await session.pushPcm(pushed, 16000);
    await nextTick();

    output.clearBuffer = () => {
      throw new Error("sync clear boom");
    };
    await expect(session.clear()).rejects.toThrow("sync clear boom");

    expect(room.rpcCalls).toEqual([]);
    expect(room.receiver.openWriter).toBeNull();
    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(pushed.buffer),
    );

    const fresh = new Int16Array(6400).fill(9);
    await session.pushPcm(fresh, 16000);
    await session.flushSegment();
    await nextTick();
    expect(room.receiver.segments).toHaveLength(2);
    expect(concatChunks(room.receiver.segments[1]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );
    await session.aclose();
  });

  it("a negative pushedDuration is ignored and the global clamp applies", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const positions: number[] = [];
    session.audioOutput!.on("playbackFinished", (ev: { playbackPosition: number }) =>
      positions.push(ev.playbackPosition),
    );

    await session.pushPcm(new Int16Array(640).fill(7), 16000);
    await session.flushSegment();
    await nextTick();

    const holder = session.audioOutput! as unknown as Record<string, unknown>;
    holder.pushedDuration = -1;

    await expect(room.receiver.notifyPlaybackFinished(99, false)).resolves.toBe("ok");
    expect(positions).toEqual([99]);
    expect(session.lastHeardMs).toBe(99000);
    await session.aclose();
  });

  it("a bound-rejected finish still advances the segment counter, so the next interrupted finish resets", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.flushSegment();
    await nextTick();

    await expect(room.receiver.notifyPlaybackFinished(99, false)).resolves.toBe("reject");

    await session.pushPcm(new Int16Array(6400).fill(9), 16000);
    await expect(room.receiver.notifyPlaybackFinished(0.12, true)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(120);

    await session.clear();
    expect(room.rpcCalls).toEqual([]);
    await session.aclose();
  });

  it("two bound-rejected finishes for one segment do not over-increment the ordinal counter", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await session.flushSegment();
    await nextTick();

    await expect(room.receiver.notifyPlaybackFinished(99, false)).resolves.toBe("reject");
    await expect(room.receiver.notifyPlaybackFinished(99, false)).resolves.toBe("reject");

    await session.pushPcm(new Int16Array(6400).fill(9), 16000);
    await expect(room.receiver.notifyPlaybackFinished(0.12, true)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(120);

    await session.clear();
    expect(room.rpcCalls).toEqual([]);
    await session.aclose();
  });

  it("clear() is not blocked by an in-flight capture on a standalone output", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();

    const standalone = session.createAudioOutput(asRoom(room));
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    const originalStreamBytes = room.localParticipant.streamBytes.bind(
      room.localParticipant,
    );
    room.localParticipant.streamBytes = async (opts) => {
      await gate;
      return originalStreamBytes(opts);
    };

    const capturing = standalone.captureFrame(
      new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640),
    );
    await session.clear();

    expect(room.rpcCalls).toEqual([
      {
        destinationIdentity: "lingospeak-avatar",
        method: "lk.clear_buffer",
        payload: "",
      },
    ]);
    expect(room.receiver.clearedOpenSegments).toBe(1);

    release();
    await capturing;
    standalone.flush();
    await nextTick();
    await session.aclose();
  });

  it(
    "clear() times out when a session-output capture never settles",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      await session.pushPcm(new Int16Array(6400).fill(7), 16000);
      await nextTick();

      const writer = room.receiver.openWriter!;
      const originalWrite = writer.write.bind(writer);
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      writer.write = async (chunk) => {
        await gate;
        return originalWrite(chunk);
      };

      const capturing = output.captureFrame(
        new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640),
      );
      await expect(session.clear()).rejects.toThrow(/in-flight captures/);

      release();
      await capturing;
      await session.aclose();
    },
  );

  it(
    "pushPcm capture that never settles times out and interrupts the segment (PR19 parity)",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));

      await session.pushPcm(new Int16Array(6400).fill(7), 16000);
      await nextTick();

      const writer = room.receiver.openWriter!;
      const originalWrite = writer.write.bind(writer);
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      writer.write = async (chunk) => {
        await gate;
        return originalWrite(chunk);
      };

      const pushing = session.pushPcm(new Int16Array(12800).fill(9), 16000);
      await expect(pushing).rejects.toThrow(/timed out/);

      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);
      expect(room.receiver.clearedOpenSegments).toBe(1);

      release();
      await nextTick();
      await session.aclose();
    },
  );

  it(
    "clear() interrupts the segment even when an in-flight capture never settles (PR87/PR19 parity)",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      await session.pushPcm(new Int16Array(6400).fill(7), 16000);
      await nextTick();

      const writer = room.receiver.openWriter!;
      const originalWrite = writer.write.bind(writer);
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      writer.write = async (chunk) => {
        await gate;
        return originalWrite(chunk);
      };

      const capturing = output.captureFrame(
        new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640),
      );
      await expect(session.clear()).rejects.toThrow(/in-flight captures/);

      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);
      expect(room.receiver.clearedOpenSegments).toBe(1);

      release();
      await capturing;
      await session.aclose();
    },
  );

  it(
    "a capture completing after a timed-out clear does not reopen segment tracking (PR84 epoch parity)",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      await session.pushPcm(new Int16Array(6400).fill(7), 16000);
      await nextTick();

      const writer = room.receiver.openWriter!;
      const originalWrite = writer.write.bind(writer);
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      writer.write = async (chunk) => {
        await gate;
        return originalWrite(chunk);
      };

      const capturing = output.captureFrame(
        new AudioFrame(new Int16Array(640).fill(9), 16000, 1, 640),
      );
      await expect(session.clear()).rejects.toThrow(/in-flight captures/);

      release();
      await capturing;
      await expect(room.receiver.notifyPlaybackFinished(0.4, true)).resolves.toBe("ok");
      await session.clear();
      expect(room.rpcCalls).toHaveLength(1);
      await session.aclose();
    },
  );

  it(
    "clear() during a wedged first-frame capture rejects and the next push is clean (review 6374262526)",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      // Wedge the very first capture before its first write: the SDK
      // capture awaits streamBytes, so no segment tracking has opened
      // yet when clear() runs. No writer exists at clear time, so the
      // interrupt lands when the abandoned capture settles stale and
      // its late-created stream must be discarded worker-side, never
      // delivered as a completed segment.
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      const originalStreamBytes = room.localParticipant.streamBytes.bind(
        room.localParticipant,
      );
      room.localParticipant.streamBytes = async (opts) => {
        await gate;
        return originalStreamBytes(opts);
      };

      const capturing = output.captureFrame(
        new AudioFrame(new Int16Array(640).fill(3), 16000, 1, 640),
      );
      await expect(session.clear()).rejects.toThrow(/in-flight captures/);
      expect(room.rpcCalls).toEqual([]);

      release();
      await capturing;
      for (let i = 0; i < 5; i++) {
        await nextTick();
      }
      expect(room.receiver.openWriter).toBeNull();

      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);
      expect(room.receiver.clearedOpenSegments).toBe(1);

      const fresh = new Int16Array(6400).fill(9);
      await session.pushPcm(fresh, 16000);
      await session.flushSegment();
      await nextTick();
      expect(room.receiver.segments).toHaveLength(1);
      expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
        new Uint8Array(fresh.buffer),
      );
      await session.aclose();
    },
  );

  it(
    "an abandoned pre-write pushPcm capture never orphans a wire stream (review 6374262526)",
    { timeout: 30_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));

      // Wedge the capture before its first write (at streamBytes, not
      // at writer.write): after the timeout interrupts, the abandoned
      // SDK capture resumes and would reopen the discarded segment on
      // the wire unless the stale settle closes the orphan writer.
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      const originalStreamBytes = room.localParticipant.streamBytes.bind(
        room.localParticipant,
      );
      room.localParticipant.streamBytes = async (opts) => {
        await gate;
        return originalStreamBytes(opts);
      };

      const pushing = session.pushPcm(new Int16Array(6400).fill(7), 16000);
      await expect(pushing).rejects.toThrow(/timed out/);
      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);

      release();
      for (let i = 0; i < 5; i++) {
        await nextTick();
      }
      expect(room.receiver.openWriter).toBeNull();

      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);
      expect(room.receiver.clearedOpenSegments).toBe(1);

      const fresh = new Int16Array(6400).fill(9);
      await session.pushPcm(fresh, 16000);
      await session.flushSegment();
      await nextTick();
      expect(room.receiver.segments).toHaveLength(1);
      expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
        new Uint8Array(fresh.buffer),
      );
      await session.aclose();
    },
  );

  it(
    "clear() during a first frame wedged at the write interrupts the live wire stream (review 6374479527)",
    { timeout: 20_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      // Wedge the very first capture at writer.write: the SDK writer —
      // a worker-visible stream — already exists before clear() runs,
      // even though no segment tracking has opened. clear() must send
      // lk.clear_buffer for that stream, not just surface its timeout.
      const { promise: gate, resolve: release } = Promise.withResolvers<void>();
      const originalStreamBytes = room.localParticipant.streamBytes.bind(
        room.localParticipant,
      );
      room.localParticipant.streamBytes = async (opts) => {
        const writer = await originalStreamBytes(opts);
        const originalWrite = writer.write.bind(writer);
        writer.write = async (chunk) => {
          await gate;
          return originalWrite(chunk);
        };
        return writer;
      };

      const capturing = output.captureFrame(
        new AudioFrame(new Int16Array(640).fill(3), 16000, 1, 640),
      );
      for (let i = 0; i < 20 && room.receiver.openWriter === null; i++) {
        await nextTick();
      }
      expect(room.receiver.openWriter).not.toBeNull();
      await expect(session.clear()).rejects.toThrow(/in-flight captures/);
      expect(room.rpcCalls).toEqual([
        {
          destinationIdentity: "lingospeak-avatar",
          method: "lk.clear_buffer",
          payload: "",
        },
      ]);
      expect(room.receiver.clearedOpenSegments).toBe(1);

      release();
      await capturing;
      for (let i = 0; i < 5; i++) {
        await nextTick();
      }
      expect(room.receiver.openWriter).toBeNull();

      const fresh = new Int16Array(6400).fill(9);
      await session.pushPcm(fresh, 16000);
      await session.flushSegment();
      await nextTick();
      expect(room.receiver.segments).toHaveLength(1);
      expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
        new Uint8Array(fresh.buffer),
      );
      await session.aclose();
    },
  );

  it("aclose() waits for queued sender work instead of resolving under it (PR63 parity)", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    const originalStreamBytes = room.localParticipant.streamBytes.bind(
      room.localParticipant,
    );
    room.localParticipant.streamBytes = async (opts) => {
      await gate;
      return originalStreamBytes(opts);
    };

    const pushing = session.pushPcm(new Int16Array(6400).fill(7), 16000);
    let acloseSettled = false;
    const closing = session.aclose().then(() => {
      acloseSettled = true;
    });
    await nextTick();
    await nextTick();
    try {
      expect(acloseSettled).toBe(false);
    } finally {
      release();
    }

    await pushing;
    await closing;
    expect(acloseSettled).toBe(true);
    expect(room.receiver.openWriter).not.toBeNull();
    expect(concatChunks(room.receiver.openWriter!.chunks)).toEqual(
      new Uint8Array(new Int16Array(6400).fill(7).buffer),
    );
    await session.aclose();
  });

  it("a framework capture completing during the gated writer close does not reopen tracking", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const output = session.audioOutput!;

    await session.pushPcm(new Int16Array(6400).fill(7), 16000);
    await nextTick();

    const writer = room.receiver.openWriter!;
    const originalClose = writer.close.bind(writer);
    const { promise: gate, resolve: release } = Promise.withResolvers<void>();
    writer.close = async () => {
      await gate;
      await originalClose();
    };

    const clearing = session.clear();
    await nextTick();
    await output.captureFrame(new AudioFrame(new Int16Array(441).fill(3), 44100, 1, 441));

    release();
    await clearing;

    const fresh = new Int16Array(6400).fill(9);
    await session.pushPcm(fresh, 16000);
    await session.flushSegment();
    await nextTick();

    expect(room.receiver.segments).toHaveLength(1);
    expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
      new Uint8Array(fresh.buffer),
    );
    await session.aclose();
  });

  it("a finished event at 0.04 after one pushed frame sets lastHeardMs to 40", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(640).fill(7), 16000);
    await expect(room.receiver.notifyPlaybackFinished(0.04, true)).resolves.toBe("ok");
    expect(session.lastHeardMs).toBe(40);
    await session.aclose();
  });

  it("playbackFinished positions are bounded by the pushed duration (2.0 s captured)", async () => {
    const room = new FakeRoom();
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    const positions: number[] = [];
    session.audioOutput!.on("playbackFinished", (ev: { playbackPosition: number }) =>
      positions.push(ev.playbackPosition),
    );

    await session.pushPcm(new Int16Array(96000).fill(7), 48000);
    await session.flushSegment();
    await nextTick();

    await expect(room.receiver.notifyPlaybackFinished(1.5, false)).resolves.toBe("ok");
    expect(positions).toEqual([1.5]);

    await session.pushPcm(new Int16Array(96000).fill(8), 48000);
    await session.flushSegment();
    await nextTick();

    await expect(room.receiver.notifyPlaybackFinished(2.04, false)).resolves.toBe("ok");
    expect(positions[0]).toBe(1.5);
    expect(positions[1]).toBeCloseTo(2.0, 10);

    for (const [method, payload, caller] of [
      [
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: 99.0, interrupted: false }),
        undefined,
      ],
      [
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: -1.0, interrupted: false }),
        undefined,
      ],
      [RPC_PLAYBACK_FINISHED, '{"playback_position":NaN,"interrupted":false}', undefined],
      [
        RPC_PLAYBACK_FINISHED,
        '{"playback_position":Infinity,"interrupted":false}',
        undefined,
      ],
      [
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: 1.0, interrupted: 1 }),
        undefined,
      ],
      [
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: 1.0, interrupted: "yes" }),
        undefined,
      ],
      [RPC_PLAYBACK_FINISHED, "not json", undefined],
      [RPC_PLAYBACK_FINISHED, "[1.5,false]", undefined],
      [
        RPC_PLAYBACK_FINISHED,
        JSON.stringify({ playback_position: 1.0, interrupted: false }),
        "someone-else",
      ],
    ] as const) {
      await expect(room.receiver.invokeSenderRpc(method, payload, caller)).resolves.toBe(
        "reject",
      );
    }
    expect(positions).toHaveLength(2);
    expect(positions[0]).toBe(1.5);
    expect(positions[1]).toBeCloseTo(2.0, 10);
    await session.aclose();
  });

  it("onPlaybackScheduled option receives valid schedules from the destination only", async () => {
    const room = new FakeRoom();
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    session.createAudioOutput(asRoom(room));
    await nextTick();

    const handler = room.localParticipant.rpcHandlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(handler).toBeDefined();
    const payload = JSON.stringify({
      segment_seq: 3,
      frame_index: 7,
      play_at_ms: 1790000000120,
      sample_rate: 24000,
      samples_per_frame: 960,
    });

    await expect(
      room.receiver.invokeSenderRpc(RPC_PLAYBACK_SCHEDULED, payload, "someone-else"),
    ).resolves.toBe("reject");
    expect(received).toEqual([]);

    await expect(
      room.receiver.invokeSenderRpc(RPC_PLAYBACK_SCHEDULED, payload),
    ).resolves.toBe("ok");
    expect(received).toHaveLength(1);
    expect(received[0]).toMatchObject({
      playAtMs: 1790000000120,
      segmentSeq: 3,
      frameIndex: 7,
      sampleRate: 24000,
      samplesPerFrame: 960,
    });
    expect(typeof received[0]!.receivedAtMs).toBe("number");
    expect(typeof received[0]!.monotonicMs).toBe("number");
    await session.aclose();
  });

  it("forwards a past-due schedule unchanged and rejects its redelivery and stale frames", async () => {
    const room = new FakeRoom();
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    session.createAudioOutput(asRoom(room));
    await nextTick();

    const schedule = (segmentSeq: number, frameIndex: number, playAtMs: number) =>
      room.receiver.invokeSenderRpc(
        RPC_PLAYBACK_SCHEDULED,
        JSON.stringify({
          segment_seq: segmentSeq,
          frame_index: frameIndex,
          play_at_ms: playAtMs,
          sample_rate: 24000,
          samples_per_frame: 960,
        }),
      );

    // play_at_ms 1000 is long past the local receipt clock: forwarded
    // unchanged for the customer sink to play immediately.
    await expect(schedule(3, 7, 1000)).resolves.toBe("ok");
    expect(received).toHaveLength(1);
    expect(received[0]).toMatchObject({ segmentSeq: 3, frameIndex: 7, playAtMs: 1000 });
    expect(received[0]!.receivedAtMs).toBeGreaterThan(1000);

    // Exact redelivery and a stale frame from the same segment reject:
    // the sink can never be handed the same frame twice.
    await expect(schedule(3, 7, 1000)).resolves.toBe("reject");
    await expect(schedule(3, 6, 2000)).resolves.toBe("reject");
    expect(received).toHaveLength(1);

    await expect(schedule(3, 8, 1040)).resolves.toBe("ok");
    expect(received.map((e) => e.frameIndex)).toEqual([7, 8]);
    await session.aclose();
  });

  it("an interrupted finish seals the segment against late schedules at session level (Python test_interrupted_finish_seals_segment_against_late_schedule)", async () => {
    const room = new FakeRoom();
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    session.createAudioOutput(asRoom(room));
    await nextTick();

    const schedule = (segmentSeq: number, frameIndex: number, playAtMs: number) =>
      room.receiver.invokeSenderRpc(
        RPC_PLAYBACK_SCHEDULED,
        JSON.stringify({
          segment_seq: segmentSeq,
          frame_index: frameIndex,
          play_at_ms: playAtMs,
          sample_rate: 24000,
          samples_per_frame: 960,
        }),
      );

    await expect(schedule(3, 7, 1000)).resolves.toBe("ok");
    await expect(room.receiver.notifyPlaybackFinished(0.28, true)).resolves.toBe("ok");
    // Late schedule for the interrupted segment: rejected, and the
    // customer sink never sees it.
    await expect(schedule(3, 8, 1040)).resolves.toBe("reject");
    await expect(schedule(4, 0, 1080)).resolves.toBe("ok");
    expect(received.map((e) => [e.segmentSeq, e.frameIndex, e.playAtMs])).toEqual([
      [3, 7, 1000],
      [4, 0, 1080],
    ]);
    await session.aclose();
  });

  it("without onPlaybackScheduled the scheduled handler still registers and returns ok", async () => {
    const room = new FakeRoom();
    const session = new LingospeakAvatarSession();
    session.createAudioOutput(asRoom(room));
    await nextTick();

    expect(room.localParticipant.rpcHandlers.get(RPC_PLAYBACK_SCHEDULED)).toBeDefined();
    const payload = JSON.stringify({
      segment_seq: 3,
      frame_index: 7,
      play_at_ms: 1790000000120,
      sample_rate: 24000,
      samples_per_frame: 960,
    });
    await expect(
      room.receiver.invokeSenderRpc(RPC_PLAYBACK_SCHEDULED, payload),
    ).resolves.toBe("ok");
    await session.aclose();
  });

  it("detachFromAgentSession clears the scheduled callback and registration; later schedules reject", async () => {
    const room = new FakeRoom();
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    session.createAudioOutput(asRoom(room));
    await nextTick();
    const handler = room.localParticipant.rpcHandlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(handler).toBeDefined();
    const payload = JSON.stringify({
      segment_seq: 3,
      frame_index: 7,
      play_at_ms: 1790000000120,
      sample_rate: 24000,
      samples_per_frame: 960,
    });
    const nextPayload = JSON.stringify({
      segment_seq: 3,
      frame_index: 8,
      play_at_ms: 1790000000160,
      sample_rate: 24000,
      samples_per_frame: 960,
    });

    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");
    expect(received).toHaveLength(1);

    session.detachFromAgentSession();
    expect(room.localParticipant.rpcHandlers.has(RPC_PLAYBACK_SCHEDULED)).toBe(false);
    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload: nextPayload }),
    ).resolves.toBe("reject");
    expect(received).toHaveLength(1);
    await session.aclose();
  });

  it("aclose clears the scheduled callback and registration; later schedules reject", async () => {
    const room = new FakeRoom();
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    session.createAudioOutput(asRoom(room));
    await nextTick();
    const handler = room.localParticipant.rpcHandlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(handler).toBeDefined();
    const payload = JSON.stringify({
      segment_seq: 3,
      frame_index: 7,
      play_at_ms: 1790000000120,
      sample_rate: 24000,
      samples_per_frame: 960,
    });
    const nextPayload = JSON.stringify({
      segment_seq: 3,
      frame_index: 8,
      play_at_ms: 1790000000160,
      sample_rate: 24000,
      samples_per_frame: 960,
    });

    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");
    expect(received).toHaveLength(1);

    await session.aclose();
    expect(room.localParticipant.rpcHandlers.has(RPC_PLAYBACK_SCHEDULED)).toBe(false);
    await expect(
      handler!({ callerIdentity: "lingospeak-avatar", payload: nextPayload }),
    ).resolves.toBe("reject");
    expect(received).toHaveLength(1);
  });

  it("replacing the output on a second room clears the first room scheduled handler", async () => {
    const received: PlaybackScheduledPayload[] = [];
    const session = new LingospeakAvatarSession({
      onPlaybackScheduled: (event) => received.push(event),
    });
    const firstRoom = new FakeRoom();
    session.createAudioOutput(asRoom(firstRoom));
    await nextTick();
    const firstHandler =
      firstRoom.localParticipant.rpcHandlers.get(RPC_PLAYBACK_SCHEDULED);
    expect(firstHandler).toBeDefined();
    const payload = JSON.stringify({
      segment_seq: 3,
      frame_index: 7,
      play_at_ms: 1790000000120,
      sample_rate: 24000,
      samples_per_frame: 960,
    });

    await expect(
      firstHandler!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("ok");
    expect(received).toHaveLength(1);

    const secondRoom = new FakeRoom();
    session.createAudioOutput(asRoom(secondRoom));
    await nextTick();

    expect(firstRoom.localParticipant.rpcHandlers.has(RPC_PLAYBACK_SCHEDULED)).toBe(
      false,
    );
    await expect(
      firstHandler!({ callerIdentity: "lingospeak-avatar", payload }),
    ).resolves.toBe("reject");
    expect(received).toHaveLength(1);

    await expect(
      secondRoom.receiver.invokeSenderRpc(RPC_PLAYBACK_SCHEDULED, payload),
    ).resolves.toBe("ok");
    expect(received).toHaveLength(2);
    await session.aclose();
  });
});
