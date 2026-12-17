/**
 * Listening-state sender proof (P1.7 sender side): `setState`,
 * AgentSession auto-wiring, and the `lingospeak.set_state` RPC against
 * `FakeRoom`. Mirrors the Python datastream sender cases in
 * `test_listening_state.py` step for step: user speaking maps to
 * `listening`, agent thinking to `thinking`, otherwise `idle`;
 * deduplicated against the last acknowledged state; a failed RPC is
 * debug-logged, never thrown into the session, and retried on the
 * next state change.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession, AgentState, UserState } from "@livekit/agents";
import type { Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LingospeakAvatarSession } from "../src/avatar-session.js";
import { RPC_SET_STATE } from "../src/constants.js";
import { FakeRoom, nextTick, type RpcCall } from "./mock-receiver.js";

initializeLogger({ pretty: false, level: "silent" });

const DESTINATION = "lingospeak-avatar";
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

function setStateCall(payload: string): RpcCall {
  return { destinationIdentity: DESTINATION, method: RPC_SET_STATE, payload };
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("listening state sender", () => {
  it("start() wiring maps user/agent states to set_state RPCs, deduplicated", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    await session.start(asAgentSession(agent), asRoom(room));
    await nextTick();
    // Initial mapped state is idle, the sent default: no RPC.
    expect(room.rpcCalls).toEqual([]);

    agent.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });

    // Listening wins over agent thinking; unchanged state is not resent.
    agent.emitAgentState("thinking");
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("listening")]);

    agent.emitUserState("listening");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([
        setStateCall("listening"),
        setStateCall("thinking"),
      ]);
    });

    agent.emitAgentState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([
        setStateCall("listening"),
        setStateCall("thinking"),
        setStateCall("idle"),
      ]);
    });

    await session.aclose();
  });

  it("sends listening immediately while a PCM segment is open (no sender deferral)", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    await session.pushPcm(new Int16Array(1600).fill(7), 16000);
    agent.emitUserState("speaking");
    await nextTick();

    expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    // The segment is still open: nothing flushed to the receiver yet.
    expect(room.receiver.segments).toEqual([]);

    await session.flushSegment();
    await session.aclose();
  });

  it("a failed set-state RPC stays unsent and retries on the next wired change", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    await nextTick();
    expect(room.rpcCalls).toEqual([]);

    room.failSetState = 1;
    agent.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });
    await nextTick();
    // Still exactly one (failed) attempt; emitting throws nothing.
    expect(room.rpcCalls).toEqual([setStateCall("listening")]);

    // Agent thinking changes nothing mapped (user speaking still wins),
    // but the still-desired listening state is retried.
    agent.emitAgentState("thinking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([
        setStateCall("listening"),
        setStateCall("listening"),
      ]);
    });

    await session.aclose();
  });

  it("manual setState sends once, deduplicates, and rejects unknown states", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    session.setState("thinking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("thinking")]);
    });
    expect(room.localParticipant.rpcResponseTimeouts).toEqual([5000]);

    session.setState("thinking");
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("thinking")]);

    expect(() => session.setState("bogus" as never)).toThrow(
      /unknown avatar state/,
    );
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("thinking")]);

    // Sent state is unchanged by the rejected call: thinking is still
    // the acknowledged state, so repeating it sends nothing.
    session.setState("thinking");
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("thinking")]);

    await session.aclose();
  });

  it("attachToAgentSession wires a createAudioOutput-only session; detach unwires", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();

    session.createAudioOutput(asRoom(room));
    session.attachToAgentSession(asAgentSession(agent), asRoom(room));
    expect(() => session.attachToAgentSession(asAgentSession(agent), asRoom(room))).toThrow(
      /already attached/,
    );
    await nextTick();
    expect(room.rpcCalls).toEqual([]);

    agent.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });

    session.detachFromAgentSession();
    expect(agent.listenerCount(USER_STATE_CHANGED)).toBe(0);
    expect(agent.listenerCount(AGENT_STATE_CHANGED)).toBe(0);
    agent.emitUserState("listening");
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    expect(() => session.setState("idle")).toThrow(/not started/);
  });

  it("attach applies the current mapped state immediately", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    agent.userState = "speaking";
    const session = new LingospeakAvatarSession();

    session.createAudioOutput(asRoom(room));
    session.attachToAgentSession(asAgentSession(agent), asRoom(room));

    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });
    session.detachFromAgentSession();
  });

  it("attachToAgentSession after start() throws already-started", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    expect(() => session.attachToAgentSession(asAgentSession(agent), asRoom(room))).toThrow(
      /already started/,
    );
    await session.aclose();
  });

  it("a rejected (\"reject\" response) set-state RPC stays unsent and retries", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));
    await nextTick();
    expect(room.rpcCalls).toEqual([]);

    room.rejectSetState = 1;
    agent.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("listening")]);

    agent.emitAgentState("thinking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([
        setStateCall("listening"),
        setStateCall("listening"),
      ]);
    });

    await session.aclose();
  });

  it("start() after attachToAgentSession throws already-attached and keeps the first wiring", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    session.createAudioOutput(asRoom(room));
    session.attachToAgentSession(asAgentSession(agent), asRoom(room));

    const room2 = new FakeRoom(DESTINATION);
    const agent2 = new FakeAgentSession();
    await expect(
      session.start(asAgentSession(agent2), asRoom(room2)),
    ).rejects.toThrow(/already attached/);
    expect(agent2.listenerCount(USER_STATE_CHANGED)).toBe(0);
    expect(agent2.listenerCount(AGENT_STATE_CHANGED)).toBe(0);
    expect(room2.rpcCalls).toEqual([]);

    agent.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });
    expect(room2.rpcCalls).toEqual([]);

    session.detachFromAgentSession();
    expect(agent.listenerCount(USER_STATE_CHANGED)).toBe(0);
    expect(agent.listenerCount(AGENT_STATE_CHANGED)).toBe(0);
  });

  it("detach in attach mode resets sent state, so a new room gets the RPC", async () => {
    const room1 = new FakeRoom(DESTINATION);
    const agent1 = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    session.createAudioOutput(asRoom(room1));
    session.attachToAgentSession(asAgentSession(agent1), asRoom(room1));
    agent1.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room1.rpcCalls).toEqual([setStateCall("listening")]);
    });

    session.detachFromAgentSession();
    const room2 = new FakeRoom(DESTINATION);
    const agent2 = new FakeAgentSession();
    session.attachToAgentSession(asAgentSession(agent2), asRoom(room2));
    await nextTick();
    expect(room2.rpcCalls).toEqual([]);

    agent2.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room2.rpcCalls).toEqual([setStateCall("listening")]);
    });
    session.detachFromAgentSession();
  });

  it("aclose resets sent state, so reattaching with a speaking user sends listening", async () => {
    const room1 = new FakeRoom(DESTINATION);
    const agent1 = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent1), asRoom(room1));
    agent1.emitUserState("speaking");
    await vi.waitFor(() => {
      expect(room1.rpcCalls).toEqual([setStateCall("listening")]);
    });
    await session.aclose();

    const room2 = new FakeRoom(DESTINATION);
    const agent2 = new FakeAgentSession();
    agent2.userState = "speaking";
    session.attachToAgentSession(asAgentSession(agent2), asRoom(room2));
    await vi.waitFor(() => {
      expect(room2.rpcCalls).toEqual([setStateCall("listening")]);
    });
    session.detachFromAgentSession();
  });

  it("a setState issued during a failing flight survives detach and reattach", async () => {
    const room1 = new FakeRoom(DESTINATION);
    const agent1 = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    session.createAudioOutput(asRoom(room1));
    session.attachToAgentSession(asAgentSession(agent1), asRoom(room1));

    const flight = Promise.withResolvers<string>();
    room1.localParticipant.performRpc = () => flight.promise;

    agent1.emitUserState("speaking");
    await nextTick();

    session.detachFromAgentSession();
    const room2 = new FakeRoom(DESTINATION);
    const agent2 = new FakeAgentSession();
    agent2.userState = "speaking";
    session.attachToAgentSession(asAgentSession(agent2), asRoom(room2));

    flight.reject(new Error("flight failed"));
    await vi.waitFor(() => {
      expect(room2.rpcCalls).toEqual([setStateCall("listening")]);
    });
    session.detachFromAgentSession();
  });

  it("a desired state that goes A-B-A during a failing flight is retried", async () => {
    const room = new FakeRoom(DESTINATION);
    const agent = new FakeAgentSession();
    const session = new LingospeakAvatarSession();
    await session.start(asAgentSession(agent), asRoom(room));

    const flight = Promise.withResolvers<string>();
    const realPerformRpc = room.localParticipant.performRpc.bind(
      room.localParticipant,
    );
    let gated = true;
    room.localParticipant.performRpc = (req) => {
      if (gated) {
        gated = false;
        room.localParticipant.rpcResponseTimeouts.push(req.responseTimeout);
        return flight.promise;
      }
      return realPerformRpc(req);
    };

    session.setState("listening");
    await nextTick();
    // Desired goes listening -> thinking -> listening during the flight;
    // comparing state names at flight end would miss the change.
    session.setState("thinking");
    session.setState("listening");
    flight.reject(new Error("flight failed"));

    await vi.waitFor(() => {
      expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    });
    await nextTick();
    expect(room.rpcCalls).toEqual([setStateCall("listening")]);
    expect(room.localParticipant.rpcResponseTimeouts).toEqual([5000, 5000]);

    await session.aclose();
  });

  it("setState before start or attach throws not-started", async () => {
    const room = new FakeRoom(DESTINATION);
    const session = new LingospeakAvatarSession();
    expect(() => session.setState("listening")).toThrow(/not started/);

    session.createAudioOutput(asRoom(room));
    expect(() => session.setState("listening")).toThrow(/not started/);
    expect(room.rpcCalls).toEqual([]);
  });
});
