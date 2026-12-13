/**
 * `LingospeakAvatarSession` wiring against fakes for the two surfaces the
 * base class touches: a minimal `AgentSession` (`output.audio`, `_started`,
 * emitter) and `FakeRoom`. Participant *removal* on `aclose()` is base-class
 * behavior that only runs inside a LiveKit job context (server API call);
 * outside one, `super.aclose()` rolls back listener/registration state,
 * which is what these tests assert — no removal call is faked.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it } from "vitest";
import {
  DEFAULT_DESTINATION_IDENTITY,
  LingospeakAvatarSession,
} from "../src/avatar-session.js";
import { FakeRoom, nextTick } from "./mock-receiver.js";

initializeLogger({ pretty: false, level: "silent" });

// AgentSessionEventTypes.ConversationItemAdded in @livekit/agents 1.11.0.
const CONVERSATION_ITEM_ADDED = "conversation_item_added";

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
    await expect(
      session.start(asAgentSession(agent), asRoom(room)),
    ).rejects.toThrow("may only be called once");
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
    const error = await session
      .waitForJoin({ timeout: 150 })
      .then(() => null, (caught: unknown) => caught);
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
    const error = await session
      .waitForJoin({ timeout: 150 })
      .then(() => null, (caught: unknown) => caught);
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

      await output!.captureFrame(
        new AudioFrame(new Int16Array(480).fill(5), 48000, 1, 480),
      );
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
});
