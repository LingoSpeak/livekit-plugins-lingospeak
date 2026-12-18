import { log, type PlaybackFinishedEvent } from "@livekit/agents";
import { RoomEvent } from "@livekit/rtc-node";
import type { Room } from "@livekit/rtc-node";
import {
  RPC_PLAYBACK_FINISHED,
  RPC_PLAYBACK_SCHEDULED,
  RPC_PLAYBACK_STARTED,
} from "./constants.js";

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
 * room in a process. A second session on a new room in the same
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
 * The returned clear function unregisters the scheduled method, so
 * SDK-registered started and finished handlers are left in place.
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
  /** Participant identity that invoked the RPC. Handlers reject any caller other than the configured destination identity. */
  callerIdentity: string;
  /** Raw RPC payload string, as sent by the caller. */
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
  onPlaybackScheduled?(event: PlaybackScheduledPayload): void;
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

/**
 * A customer-playback schedule for one speech frame, plus its receipt
 * timestamps. `playAtMs` is the worker's absolute epoch-millisecond
 * playout time for the frame on the lip timeline. `receivedAtMs` and
 * `monotonicMs` always come from the local receipt clocks, as on
 * `PlaybackFinishedPayload`.
 */
export interface PlaybackScheduledPayload {
  playAtMs: number;
  segmentSeq: number;
  frameIndex: number;
  sampleRate: number;
  samplesPerFrame: number;
  receivedAtMs: number;
  monotonicMs: number;
}

/**
 * Maximum accepted `lingospeak.playback_scheduled` payload size, in
 * UTF-8 bytes. Mirrors the Python sender's cap: a schedule payload is
 * five small integers, so anything near the cap is already not one.
 */
export const MAX_SCHEDULE_PAYLOAD_BYTES = 4096;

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
 * `now` defaults to `Date.now` and `monotonicNow` to
 * `performance.now`.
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

const SCHEDULED_WIRE_KEYS = [
  "segment_seq",
  "frame_index",
  "play_at_ms",
  "sample_rate",
  "samples_per_frame",
] as const;

function integerFieldOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) ? value : null;
}

/**
 * Scans raw JSON number tokens (outside strings) before parsing.
 * Returns true when any token uses non-integer syntax (a fraction or
 * exponent part, so `3.0` and `24e3` reject even though they parse to
 * integral JS numbers, matching the Python sender's `type(x) is int`)
 * or when an integer token's magnitude passes 2**53 - 1, past which
 * JS numbers lose precision (Python ints do not, but `segment_seq`
 * and `frame_index` are small counters on the wire, and `play_at_ms`
 * is already bounded below 2**53). Runs only on payloads already
 * inside the 4096-byte cap.
 */
function hasUnsafeRawNumberToken(payload: string): boolean {
  for (let i = 0; i < payload.length;) {
    const code = payload.charCodeAt(i);
    if (code === 34) {
      i += 1;
      while (i < payload.length) {
        const inner = payload.charCodeAt(i);
        if (inner === 92) {
          i += 2;
          continue;
        }
        i += 1;
        if (inner === 34) {
          break;
        }
      }
      continue;
    }
    if (code === 45 || (code >= 48 && code <= 57)) {
      const start = i;
      i += 1;
      while (i < payload.length) {
        const part = payload.charCodeAt(i);
        if (
          (part >= 48 && part <= 57) ||
          part === 46 ||
          part === 101 ||
          part === 69 ||
          part === 43 ||
          part === 45
        ) {
          i += 1;
        } else {
          break;
        }
      }
      const token = payload.slice(start, i);
      if (!/^-?(0|[1-9]\d*)$/.test(token)) {
        return true;
      }
      const value = BigInt(token);
      if (value > 9007199254740991n || value < -9007199254740991n) {
        return true;
      }
      continue;
    }
    i += 1;
  }
  return false;
}

/**
 * Parses and validates one `lingospeak.playback_scheduled` payload.
 * Mirrors the Python sender: the payload must be a JSON object
 * with precisely the five snake_case wire keys, every value a true
 * integer (booleans, floats and numeric strings reject), within the
 * Python bounds (`segment_seq` and `frame_index` below 2**63 in
 * Python, tightened here to the JS safe-integer range by the raw
 * token scan, `play_at_ms` from 0 to below 2**53, `sample_rate` in
 * 1000..384000, `samples_per_frame` in 1..sample_rate), and at most
 * `MAX_SCHEDULE_PAYLOAD_BYTES` UTF-8 bytes. Raw number tokens are
 * scanned before parsing, so non-integer syntax (`3.0`, `24e3`)
 * rejects even though it parses to an integral JS number. Unlike the finished
 * parser there is no clamping, no defaulting and no camelCase
 * fallback: a clamped or defaulted schedule time would silently
 * desync the customer's sink, and the worker only ever sends the
 * five snake_case keys. Receipt stamps always come from the local
 * clocks. Returns `null` for anything rejected. `now` defaults to
 * `Date.now` and `monotonicNow` to `performance.now`.
 */
export function parsePlaybackScheduledPayload(
  payload: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
): PlaybackScheduledPayload | null {
  if (typeof payload !== "string" || payload.length > MAX_SCHEDULE_PAYLOAD_BYTES) {
    return null;
  }
  if (new TextEncoder().encode(payload).length > MAX_SCHEDULE_PAYLOAD_BYTES) {
    return null;
  }
  if (hasUnsafeRawNumberToken(payload)) {
    return null;
  }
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
  const keys = Object.keys(raw);
  if (
    keys.length !== SCHEDULED_WIRE_KEYS.length ||
    !SCHEDULED_WIRE_KEYS.every((key) => key in raw)
  ) {
    return null;
  }
  const segmentSeq = integerFieldOrNull(raw.segment_seq);
  const frameIndex = integerFieldOrNull(raw.frame_index);
  const playAtMs = integerFieldOrNull(raw.play_at_ms);
  const sampleRate = integerFieldOrNull(raw.sample_rate);
  const samplesPerFrame = integerFieldOrNull(raw.samples_per_frame);
  if (
    segmentSeq === null ||
    frameIndex === null ||
    playAtMs === null ||
    sampleRate === null ||
    samplesPerFrame === null
  ) {
    return null;
  }
  if (
    segmentSeq < 0 ||
    segmentSeq >= 2 ** 63 ||
    frameIndex < 0 ||
    frameIndex >= 2 ** 63 ||
    playAtMs < 0 ||
    playAtMs >= 2 ** 53 ||
    sampleRate < 1000 ||
    sampleRate > 384000 ||
    samplesPerFrame < 1 ||
    samplesPerFrame > sampleRate
  ) {
    return null;
  }
  const monotonicMs = finiteNumberOr(monotonicNow(), 0);
  const receivedAtMs = finiteNumberOr(now(), monotonicMs);
  return { playAtMs, segmentSeq, frameIndex, sampleRate, samplesPerFrame, receivedAtMs, monotonicMs };
}

/**
 * Ordering and seal state shared by the finished and scheduled
 * handlers one sender output registers on a room. Mirrors the Python
 * sender (`avatar.py` `_handle_playback_finished` /
 * `_handle_playback_scheduled`): an accepted interrupted finish seals
 * the last accepted schedule segment, and a later schedule for the
 * sealed segment (or an older one) rejects without advancing state,
 * while the next segment's first accepted schedule clears the seal.
 * A normal finish never seals, matching the Python sender where the
 * scheduled tail of a finished segment still plays.
 */
export interface PlaybackScheduleOrderingState {
  lastSegmentSeq: number | null;
  lastFrameIndex: number | null;
  lastPlayAtMs: number | null;
  sealedSegmentSeq: number | null;
}

export function createPlaybackScheduleOrderingState(): PlaybackScheduleOrderingState {
  return {
    lastSegmentSeq: null,
    lastFrameIndex: null,
    lastPlayAtMs: null,
    sealedSegmentSeq: null,
  };
}

export function createPlaybackFinishedHandler(
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
  maxPositionSeconds?: () => number | undefined,
  onDestinationReject?: () => void,
  scheduleState?: PlaybackScheduleOrderingState,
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
    if (
      parsed.interrupted &&
      scheduleState !== undefined &&
      scheduleState.lastSegmentSeq !== null
    ) {
      scheduleState.sealedSegmentSeq = scheduleState.lastSegmentSeq;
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
 * Creates the `lingospeak.playback_scheduled` handler for one target.
 * Ordering state lives in `scheduleState` (one shared with the
 * finished handler when registered through
 * `registerPlaybackRpcHandlers`, so an accepted interrupted finish
 * can seal the current segment): `segment_seq` never
 * decreases, `frame_index` strictly increases within a segment, and
 * `play_at_ms` never decreases (mirroring the Python sender). A
 * caller mismatch, a parse failure, a sealed-segment schedule and
 * an ordering violation all
 * return `"reject"` without advancing that state, so a dropped or
 * forged frame cannot wedge the following real ones. An accepted
 * payload advances the state first, then calls
 * `target.onPlaybackScheduled` when implemented, then returns
 * `"ok"`. A throwing callback is caught and logged at warning and
 * the handler still returns `"ok"`, mirroring the Python sender: a
 * broken customer sink loses only that frame and cannot wedge later
 * schedules. The event is already consumed either way: ordering
 * advanced before the callback ran.
 */
export function createPlaybackScheduledHandler(
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  now: () => number = Date.now,
  monotonicNow: () => number = () => performance.now(),
  scheduleState: PlaybackScheduleOrderingState = createPlaybackScheduleOrderingState(),
): PlaybackRpcHandler {
  return async (data) => {
    if (data?.callerIdentity !== destinationIdentity) {
      return "reject";
    }
    const parsed = parsePlaybackScheduledPayload(data.payload, now, monotonicNow);
    if (parsed === null) {
      return "reject";
    }
    if (
      scheduleState.sealedSegmentSeq !== null &&
      parsed.segmentSeq <= scheduleState.sealedSegmentSeq
    ) {
      return "reject";
    }
    if (scheduleState.lastSegmentSeq !== null) {
      if (parsed.segmentSeq < scheduleState.lastSegmentSeq) {
        return "reject";
      }
      if (
        parsed.segmentSeq === scheduleState.lastSegmentSeq &&
        scheduleState.lastFrameIndex !== null &&
        parsed.frameIndex <= scheduleState.lastFrameIndex
      ) {
        return "reject";
      }
      if (
        scheduleState.lastPlayAtMs !== null &&
        parsed.playAtMs < scheduleState.lastPlayAtMs
      ) {
        return "reject";
      }
    }
    scheduleState.lastSegmentSeq = parsed.segmentSeq;
    scheduleState.lastFrameIndex = parsed.frameIndex;
    scheduleState.lastPlayAtMs = parsed.playAtMs;
    scheduleState.sealedSegmentSeq = null;
    try {
      target.onPlaybackScheduled?.(parsed);
    } catch (err) {
      try {
        log().warn(
          `lingospeak playback_scheduled callback failed for ` +
            `segment_seq=${parsed.segmentSeq} ` +
            `frame_index=${parsed.frameIndex}: ` +
            `${err instanceof Error ? err.message : String(err)}`,
        );
      } catch {
        // No logger initialized in this process; the event is still
        // consumed and later schedules are unaffected.
      }
    }
    return "ok";
  };
}

/**
 * Registers playback RPC handlers bound to `target` on `room`.
 * Mirrors the SDK's own registration conditions: finished and
 * scheduled always, started only when playback start is awaited
 * (`waitPlaybackStart`); with `waitPlaybackStart` false the output
 * emits started eagerly on
 * first frame and no started handler is registered. Safe to call on
 * every join: `registerRpcMethod` overwrites any existing handler for
 * the method on that participant. Registration is also re-applied on
 * the next immediate tick: the SDK output constructor asynchronously
 * registers its own process-global handler, and on the first room in
 * a process that registration would otherwise overwrite these
 * validated handlers after this call returns. Returns a clear
 * function: once called, no registration path (immediate tick or
 * room reconnect) re-registers, the scheduled method is
 * unregistered from the participant, and any later invoke of the
 * captured scheduled handler rejects. Clearing is idempotent.
 */
export function registerPlaybackRpcHandlers(
  room: Room,
  target: PlaybackRpcTarget,
  destinationIdentity: string,
  waitPlaybackStart: boolean,
  maxPositionSeconds?: () => number | undefined,
  onDestinationReject?: () => void,
): () => void {
  const scheduleState = createPlaybackScheduleOrderingState();
  const finished = createPlaybackFinishedHandler(
    target,
    destinationIdentity,
    undefined,
    undefined,
    maxPositionSeconds,
    onDestinationReject,
    scheduleState,
  );
  const started = waitPlaybackStart
    ? createPlaybackStartedHandler(target, destinationIdentity)
    : null;
  let cleared = false;
  const scheduledInner = createPlaybackScheduledHandler(
    target,
    destinationIdentity,
    undefined,
    undefined,
    scheduleState,
  );
  const scheduled: PlaybackRpcHandler = async (data) =>
    cleared ? "reject" : scheduledInner(data);
  const register = (): void => {
    if (cleared) {
      return;
    }
    room.localParticipant?.registerRpcMethod(RPC_PLAYBACK_FINISHED, finished);
    room.localParticipant?.registerRpcMethod(RPC_PLAYBACK_SCHEDULED, scheduled);
    if (started !== null) {
      room.localParticipant?.registerRpcMethod(RPC_PLAYBACK_STARTED, started);
    }
  };
  register();
  setImmediate(register);
  let onConnectionStateChanged: (() => void) | null = null;
  if (!room.isConnected) {
    onConnectionStateChanged = (): void => {
      if (room.isConnected) {
        register();
        setImmediate(register);
        room.off(RoomEvent.ConnectionStateChanged, onConnectionStateChanged!);
        onConnectionStateChanged = null;
      }
    };
    room.on(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
  }
  return () => {
    if (cleared) {
      return;
    }
    cleared = true;
    if (onConnectionStateChanged !== null) {
      room.off(RoomEvent.ConnectionStateChanged, onConnectionStateChanged);
      onConnectionStateChanged = null;
    }
    room.localParticipant?.unregisterRpcMethod?.(RPC_PLAYBACK_SCHEDULED);
  };
}
