/**
 * Transition-stall proof, Node side (parity with Python #128,
 * `tests/test_transition_stall.py`).
 *
 * Python #128: `LingospeakVideoGenerator` awaited engine pokes inline at
 * the speech-start and interrupt transitions, so capture yielded nothing
 * for the poke's whole duration (~700 ms gaps on dev). The fix draws
 * those pokes in the background and presents paced repeats of the last
 * rest / last yielded picture until real frames queue.
 *
 * This Node package has no generator path to port that to: it is
 * sender-only. `src/index.ts` exports `LingospeakAvatarSession`, an
 * `AvatarSession` whose audio output is the SDK's
 * `DataStreamAudioOutput`; there is no engine, no poke, no video-frame
 * yield loop, and therefore nothing here that could present paced
 * repeats. Rendering (and the #128 fix) lives in the Python worker.
 *
 * What this test proves instead, with the same gap measurement shape as
 * the Python test: the sender transitions that do exist here — the
 * first captures of a segment (speech start) and `clear()` (interrupt)
 * — are not gated on worker-side draw completion. The worker's slow
 * draw is modeled as a 700 ms-delayed `playback_started` (speech start:
 * the first frames drawing behind the playout buffer) and a
 * 700 ms-delayed `clear_buffer` RPC response with no
 * `playback_finished` yet (interrupt: the closing-drain poke). If
 * either transition awaited that draw inline, the measured gap would
 * be ~700 ms; the budget below is 300 ms, mirroring the Python test's
 * 200 ms gap bound against its 700 ms poke. The delay assertions keep
 * the model honest: the worker side really is slow in these tests.
 *
 * If a video generator is ever added to this package, the surface
 * assertion fails first — port the paced-repeat semantics and measure
 * the gaps here instead of relaxing this proof.
 */
import { DataStreamAudioOutput, initializeLogger } from "@livekit/agents";
import type { AgentSession, AgentState, UserState } from "@livekit/agents";
import { AudioFrame, type Room } from "@livekit/rtc-node";
import { EventEmitter } from "node:events";
import { beforeEach, describe, expect, it } from "vitest";
import { LingospeakAvatarSession } from "../src/avatar-session.js";
import { RPC_CLEAR_BUFFER } from "../src/constants.js";
import * as plugin from "../src/index.js";
import { FakeRoom, concatChunks, nextTick, type RpcCall } from "./mock-receiver.js";

initializeLogger({ pretty: false, level: "silent" });

const PLAYBACK_STARTED = "playbackStarted";

/** Python dev measured ~700 ms pokes at both transitions (issue 260). */
const WORKER_DRAW_MS = 700;
/** Gap budget: well under the modeled draw, well over in-memory cost. */
const TRANSITION_BUDGET_MS = 300;

class FakeAgentSession extends EventEmitter {
  _started = false;
  output: { audio: unknown } = { audio: null };
  userState: UserState = "listening";
  agentState: AgentState = "initializing";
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

function asAgentSession(fake: FakeAgentSession): AgentSession {
  return fake as unknown as AgentSession;
}

function asRoom(fake: FakeRoom): Room {
  return fake as unknown as Room;
}

// Real wall-clock delay on purpose: the quantity under test is elapsed
// time between async transition operations measured with
// `performance.now()`, exactly as the Python test measures monotonic
// gaps against its sleeps. Fake timers would fake the measurement too.
function delay(ms: number): Promise<void> {
  const { promise, resolve } = Promise.withResolvers<void>();
  setTimeout(resolve, ms);
  return promise;
}

function frame(fill: number): AudioFrame {
  return new AudioFrame(new Int16Array(480).fill(fill), 48000, 1, 480);
}

function maxGap(times: number[]): number {
  let gap = 0;
  for (let i = 1; i < times.length; i += 1) {
    gap = Math.max(gap, times[i]! - times[i - 1]!);
  }
  return gap;
}

/**
 * FakeRoom whose `lk.clear_buffer` RPC is still *handled* immediately
 * (the receiver discards the open segment at once, as the Python
 * receiver does) but whose response is delayed by the modeled worker
 * draw, the way the closing-drain poke delays the worker's interrupt
 * path. The SDK's `clearBuffer()` does not await the response
 * (`void performRpc(...).catch(...)` in @livekit/agents 1.11.0), so a
 * sender that waited on it would show the full delay in `clear()`.
 */
class SlowClearRoom extends FakeRoom {
  slowClearResponse = false;
  readonly clearInitiatedAt: number[] = [];
  readonly clearRespondedAt: number[] = [];
  readonly pendingClearResponses: Promise<string>[] = [];

  override routeRpc(req: RpcCall): Promise<string> {
    if (req.method !== RPC_CLEAR_BUFFER) {
      return super.routeRpc(req);
    }
    this.clearInitiatedAt.push(performance.now());
    const handled = super.routeRpc(req);
    if (!this.slowClearResponse) {
      return handled;
    }
    const response = delay(WORKER_DRAW_MS).then(async () => {
      const result = await handled;
      this.clearRespondedAt.push(performance.now());
      return result;
    });
    this.pendingClearResponses.push(response);
    return response;
  }
}

beforeEach(() => {
  resetSdkRpcStatics();
});

describe("Node transition stalls (Python #128 parity)", () => {
  it("exports no video generator surface: the package is sender-only", () => {
    const names = Object.keys(plugin);
    expect(names.join(" ")).not.toMatch(/generator|video/i);
    const session = new LingospeakAvatarSession();
    expect(Symbol.asyncIterator in session).toBe(false);
    expect(
      (session as unknown as Record<string, unknown>)["generate"],
    ).toBeUndefined();
  });

  it(
    "speech start: first captures do not wait for the worker's first-frame draw",
    { timeout: 10_000 },
    async () => {
      const room = new FakeRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      const startedAt: number[] = [];
      output.on(PLAYBACK_STARTED, () => {
        startedAt.push(performance.now());
      });

      // The worker draws its first frames behind the playout buffer for
      // ~700 ms before it can signal playback started (Python #128).
      const t0 = performance.now();
      const started = delay(WORKER_DRAW_MS).then(() =>
        room.receiver.notifyPlaybackStarted(),
      );

      const times = [t0];
      for (let i = 0; i < 5; i += 1) {
        await output.captureFrame(frame(i + 1));
        times.push(performance.now());
      }

      // Captures landed on cadence while the worker was still drawing:
      // no playback-started gate, no ~700 ms hole at the first frame.
      expect(startedAt).toHaveLength(0);
      expect(maxGap(times)).toBeLessThan(TRANSITION_BUDGET_MS);

      output.flush();
      await nextTick();
      expect(room.receiver.segments).toHaveLength(1);

      await started;
      expect(startedAt).toHaveLength(1);
      // The model really was slow: the event arrived a draw later.
      expect(startedAt[0]! - t0).toBeGreaterThanOrEqual(WORKER_DRAW_MS - 100);

      await session.aclose();
    },
  );

  it(
    "interrupt: clear() does not wait for the worker's closing draw",
    { timeout: 10_000 },
    async () => {
      const room = new SlowClearRoom();
      const agent = new FakeAgentSession();
      const session = new LingospeakAvatarSession();
      await session.start(asAgentSession(agent), asRoom(room));
      const output = session.audioOutput!;

      await output.captureFrame(frame(7));
      await output.captureFrame(frame(8));

      // Interrupt with the worker's closing draw modeled as a 700 ms
      // `clear_buffer` response delay; no `playback_finished` is sent.
      room.slowClearResponse = true;
      const times = [performance.now()];
      await session.clear();
      times.push(performance.now());

      // The interrupt went on the wire and was handled (segment
      // discarded) immediately, but clear() resolved without waiting
      // for the delayed response — the gap stays off the ~700 ms poke.
      expect(room.clearInitiatedAt).toHaveLength(1);
      expect(room.clearRespondedAt).toHaveLength(0);
      expect(room.receiver.clearCount).toBe(1);
      expect(room.receiver.openWriter).toBeNull();

      // The first frame of the next segment lands right behind the
      // interrupt, again with no draw-sized hole.
      const fresh = frame(9);
      await output.captureFrame(fresh);
      times.push(performance.now());
      expect(maxGap(times)).toBeLessThan(TRANSITION_BUDGET_MS);

      output.flush();
      await nextTick();
      expect(room.receiver.segments).toHaveLength(1);
      expect(concatChunks(room.receiver.segments[0]!.chunks)).toEqual(
        new Uint8Array(fresh.data.buffer),
      );

      await Promise.all(room.pendingClearResponses);
      // The model really was slow: the response landed a draw later.
      expect(room.clearRespondedAt).toHaveLength(1);
      expect(
        room.clearRespondedAt[0]! - room.clearInitiatedAt[0]!,
      ).toBeGreaterThanOrEqual(WORKER_DRAW_MS - 100);

      await session.aclose();
    },
  );
});
