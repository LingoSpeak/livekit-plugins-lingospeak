import type { PlaybackFinishedEvent } from "@livekit/agents";
import { RoomEvent } from "@livekit/rtc-node";
import type { Room } from "@livekit/rtc-node";
import { RPC_PLAYBACK_FINISHED, RPC_PLAYBACK_STARTED } from "./constants.js";

/**
 * Playback RPC handlers for one `DataStreamAudioOutput` on one room.
 *
 * Workaround for `@livekit/agents` 1.11.0 `DataStreamAudioOutput`:
 * playback RPC registration is process-global there
 * (`dist/voice/avatar/datastream_io.js` statics
 * `_playbackFinishedRpcRegistered` / `_playbackStartedRpcRegistered`,
 * lines 20-23 in 1.11.0). The static `registerPlaybackFinishedRpc` /
 * `registerPlaybackStartedRpc` (lines 191-217 and 232-258) update their
 * handler map and then return early when the flag is already set, so the
 * `registerRpcMethod` call (lines 215 and 256) runs only for the first
 * room in the process. A second session on a new room in the same
 * process therefore never registers `lk.playback_started` /
 * `lk.playback_finished`, and the worker's RPCs fail with
 * "Method not supported at destination" while audio still streams.
 *
 * There is no public reset/unregister export in 1.11.0, and the static
 * register methods are public but still suppress the per-room
 * registration on rejoin. So this module registers the handlers
 * directly on each room's local participant
 * (`Room.localParticipant.registerRpcMethod`, `@livekit/rtc-node`
 * `participant.d.ts`), bound to that room's output. Registration is
 * per room by construction, so a same-process rejoin (new room, new
 * output) always gets a working handler, and concurrent rooms forward
 * to their own output instead of a process-global handler map keyed
 * only by caller identity. On the first room in a process the SDK's
 * own registration may overwrite these handlers with its dispatcher;
 * both paths forward to the same output with the same payload rules,
 * so the observable behavior is identical.
 *
 * The finished-payload parsing mirrors the SDK's internal
 * `parsePlaybackFinishedPayload` (`dist/voice/avatar/playback_payload.js`
 * in 1.11.0, not exported from the package entry point): snake_case
 * wire fields with camelCase fallbacks, non-finite positions default
 * to 0, non-string transcripts to undefined, non-boolean
 * `interrupted` to false, and invalid JSON to all defaults.
 */
export interface PlaybackRpcInvocationData {
  callerIdentity: string;
  payload: string;
}

export type PlaybackRpcHandler = (
  data: PlaybackRpcInvocationData,
) => Promise<string>;

/**
 * The public `AudioOutput` surface the handlers forward to. A
 * `DataStreamAudioOutput` satisfies this without touching its private
 * playback handlers.
 */
export interface PlaybackRpcTarget {
  onPlaybackStarted(createdAt: number): void;
  onPlaybackFinished(options: PlaybackFinishedEvent): void;
}

/**
 * A finished event plus its receipt timestamps. `receivedAtMs` is the
 * wall-clock epoch millisecond at which the RPC was received and
 * `monotonicMs` the matching `performance.now()` reading, so receivers
 * can align playback completion with frame/monotonic timelines. A
 * worker-stamped `received_at_ms` / `monotonic_ms` wire field (or its
 * camelCase fallback) wins when present and finite; otherwise the local
 * receipt clocks supply the values, so pre-timestamp payloads parse
 * unchanged apart from the added fields.
 */
export interface PlaybackFinishedPayload extends PlaybackFinishedEvent {
  receivedAtMs: number;
  monotonicMs: number;
}

function finiteNumberOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

export function parsePlaybackFinishedPayload(
  payload: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
): PlaybackFinishedPayload {
  let raw: Record<string, unknown> = {};
  try {
    const parsed: unknown = JSON.parse(payload);
    if (typeof parsed === "object" && parsed !== null) {
      raw = parsed as Record<string, unknown>;
    }
  } catch {
    raw = {};
  }
  const rawPosition = raw.playback_position ?? raw.playbackPosition;
  const playbackPosition =
    typeof rawPosition === "number" && Number.isFinite(rawPosition)
      ? rawPosition
      : 0;
  const rawTranscript =
    raw.synchronized_transcript ?? raw.synchronizedTranscript;
  const synchronizedTranscript =
    typeof rawTranscript === "string" ? rawTranscript : undefined;
  const interrupted = typeof raw.interrupted === "boolean" ? raw.interrupted : false;
  const receivedAtMs = finiteNumberOr(
    raw.received_at_ms ?? raw.receivedAtMs,
    now(),
  );
  const monotonicMs = finiteNumberOr(
    raw.monotonic_ms ?? raw.monotonicMs,
    monotonicNow(),
  );
  return { playbackPosition, interrupted, synchronizedTranscript, receivedAtMs, monotonicMs };
}

export function createPlaybackFinishedHandler(
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
): PlaybackRpcHandler {
  return async (data) => {
    if (data.callerIdentity !== destinationIdentity) {
      return "reject";
    }
    target.onPlaybackFinished(
      parsePlaybackFinishedPayload(data.payload, now, monotonicNow),
    );
    return "ok";
  };
}

export function createPlaybackStartedHandler(
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  now: () => number = Date.now,
): PlaybackRpcHandler {
  return async (data) => {
    if (data.callerIdentity !== destinationIdentity) {
      return "reject";
    }
    target.onPlaybackStarted(now());
    return "ok";
  };
}

/**
 * Registers playback RPC handlers bound to `target` on `room`.
 * Mirrors the SDK's own registration conditions: finished always,
 * started only when playback start is awaited (`waitPlaybackStart`);
 * with `waitPlaybackStart` false the output emits started eagerly on
 * first frame and no started handler is registered. Safe to call on
 * every join: `registerRpcMethod` overwrites any existing handler for
 * the method on that participant.
 */
export function registerPlaybackRpcHandlers(
  room: Room,
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  waitPlaybackStart: boolean,
): void {
  const finished = createPlaybackFinishedHandler(target, destinationIdentity);
  const started = waitPlaybackStart
    ? createPlaybackStartedHandler(target, destinationIdentity)
    : null;
  const register = (): void => {
    room.localParticipant?.registerRpcMethod(RPC_PLAYBACK_FINISHED, finished);
    if (started !== null) {
      room.localParticipant?.registerRpcMethod(RPC_PLAYBACK_STARTED, started);
    }
  };
  register();
  if (!room.isConnected) {
    const onConnectionStateChanged = (): void => {
      if (room.isConnected) {
        register();
        room.off(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
      }
    };
    room.on(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
  }
}
