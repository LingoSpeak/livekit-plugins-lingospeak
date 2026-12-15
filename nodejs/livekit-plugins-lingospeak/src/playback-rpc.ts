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
 * both paths forward to the same output, but only these handlers apply
 * the validation below (the SDK path keeps its defaulting parser).
 *
 * Finished-payload parsing extends the SDK's internal
 * `parsePlaybackFinishedPayload` (`dist/voice/avatar/playback_payload.js`
 * in 1.11.0, not exported from the package entry point) with validation
 * (security review F10): snake_case wire fields with camelCase
 * fallbacks, but invalid JSON, non-object payloads, and wrong-typed
 * present fields are rejected instead of defaulted into a finished
 * event, positions are clamped to a bounded range, transcripts are
 * capped, and receipt timestamps always come from local clocks (wire
 * timestamp fields are ignored). Missing fields keep the SDK defaults
 * (position 0, interrupted false, no transcript). The SDK's own
 * first-registration handler path still applies the SDK parser; the
 * per-room handlers registered here (including on reconnect) apply
 * these rules.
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
 * can align playback completion with frame/monotonic timelines. Both
 * always come from the local receipt clocks: wire timestamp fields
 * (`received_at_ms` / `monotonic_ms` and camelCase fallbacks) are
 * ignored, so the destination identity cannot forge alignment times.
 */
export interface PlaybackFinishedPayload extends PlaybackFinishedEvent {
  receivedAtMs: number;
  monotonicMs: number;
}

/**
 * Upper bound for a clamped `playbackPosition`, in seconds. Segments
 * are per-reply (the stream closes on flush), so an hour is far above
 * any legitimate reply; the bound only stops absurd wire values from
 * poisoning downstream playback metrics.
 */
export const MAX_PLAYBACK_POSITION_SECONDS = 3600;

/** Upper bound for a clamped `synchronizedTranscript`, in characters. */
export const MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH = 10_000;

function finiteNumberOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

/**
 * Parses and validates one `lk.playback_finished` payload. Returns
 * `null` for payloads that must not become a finished event: invalid
 * JSON, a non-object document (null, array, or primitive), or a
 * present field with the wrong type (non-number or non-finite
 * `playback_position`, non-boolean `interrupted`, non-string
 * non-null `synchronized_transcript`). Missing fields default like
 * the SDK parser, a finite position is clamped to
 * `[0, MAX_PLAYBACK_POSITION_SECONDS]`, and a transcript is truncated
 * to `MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH`. Receipt stamps always come
 * from the local clocks; wire timestamp fields are ignored.
 *
 * With `opts.maxPositionSeconds` set to a finite bound `P` (the
 * output's pushed duration for the segment), validation mirrors the
 * Python sender: a negative position or one above `P + 1.0` rejects
 * (`null`), and a position in `(P, P + 1.0]` clamps to `P`. A missing
 * or non-finite bound falls back to the global clamp above.
 */
export function parsePlaybackFinishedPayload(
  payload: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
  opts?: { maxPositionSeconds?: number },
): PlaybackFinishedPayload | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(payload);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return null;
  }
  const raw = parsed as Record<string, unknown>;
  const rawPosition = "playback_position" in raw ? raw.playback_position : raw.playbackPosition;
  if (
    rawPosition !== undefined &&
    (typeof rawPosition !== "number" || !Number.isFinite(rawPosition))
  ) {
    return null;
  }
  const rawPlaybackPosition = rawPosition === undefined ? 0 : rawPosition;
  const bound = opts?.maxPositionSeconds;
  let playbackPosition: number;
  if (typeof bound === "number" && Number.isFinite(bound) && bound >= 0) {
    if (rawPlaybackPosition < 0 || rawPlaybackPosition > bound + 1.0) {
      return null;
    }
    playbackPosition = Math.min(rawPlaybackPosition, bound);
  } else {
    playbackPosition = Math.min(
      Math.max(rawPlaybackPosition, 0),
      MAX_PLAYBACK_POSITION_SECONDS,
    );
  }
  if (raw.interrupted !== undefined && typeof raw.interrupted !== "boolean") {
    return null;
  }
  const interrupted = raw.interrupted === true;
  const rawTranscript =
    raw.synchronized_transcript ?? raw.synchronizedTranscript;
  if (
    rawTranscript !== undefined &&
    rawTranscript !== null &&
    typeof rawTranscript !== "string"
  ) {
    return null;
  }
  const synchronizedTranscript =
    typeof rawTranscript === "string"
      ? rawTranscript.slice(0, MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH)
      : undefined;
  const monotonicMs = finiteNumberOr(monotonicNow(), 0);
  const receivedAtMs = finiteNumberOr(now(), monotonicMs);
  return { playbackPosition, interrupted, synchronizedTranscript, receivedAtMs, monotonicMs };
}

export function createPlaybackFinishedHandler(
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
  maxPositionSeconds?: () => number | undefined,
  onDestinationReject?: () => void,
): PlaybackRpcHandler {
  let lastMonotonicMs = -Infinity;
  return async (data) => {
    if (data.callerIdentity !== destinationIdentity) {
      return "reject";
    }
    const parsed = parsePlaybackFinishedPayload(data.payload, now, monotonicNow, {
      maxPositionSeconds: maxPositionSeconds?.(),
    });
    if (parsed === null) {
      onDestinationReject?.();
      return "reject";
    }
    if (parsed.monotonicMs < lastMonotonicMs) {
      parsed.monotonicMs = lastMonotonicMs;
    } else {
      lastMonotonicMs = parsed.monotonicMs;
    }
    target.onPlaybackFinished(parsed);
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
 * the method on that participant. Registration is also re-applied on
 * the next immediate tick: the SDK output constructor asynchronously
 * registers its own process-global handler, and on the first room in
 * a process that registration would otherwise overwrite these
 * validated handlers after this call returns.
 */
export function registerPlaybackRpcHandlers(
  room: Room,
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  waitPlaybackStart: boolean,
  maxPositionSeconds?: () => number | undefined,
  onDestinationReject?: () => void,
): void {
  const finished = createPlaybackFinishedHandler(
    target,
    destinationIdentity,
    undefined,
    undefined,
    maxPositionSeconds,
    onDestinationReject,
  );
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
  setImmediate(register);
  if (!room.isConnected) {
    const onConnectionStateChanged = (): void => {
      if (room.isConnected) {
        register();
        setImmediate(register);
        room.off(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
      }
    };
    room.on(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
  }
}
