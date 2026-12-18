import {
  AgentSessionEventTypes,
  AvatarSession,
  DataStreamAudioOutput,
  log,
} from "@livekit/agents";
import type {
  AgentSession,
  AgentState,
  AgentStateChangedEvent,
  PlaybackFinishedEvent,
  PlaybackStartedEvent,
  UserState,
  UserStateChangedEvent,
} from "@livekit/agents";
import {
  ContinualGatheringPolicy,
  IceServer,
  IceTransportType,
  TrackKind,
} from "@livekit/rtc-node";
import type { Room, RtcConfiguration } from "@livekit/rtc-node";
import {
  chunkToFrames,
  PcmSegmentBuffer,
  validateNumChannels,
  validateSampleRate,
  type PcmSamples,
} from "./pcm.js";
import { RPC_SET_STATE, type AvatarState } from "./constants.js";
import {
  registerPlaybackRpcHandlers,
  type PlaybackRpcTarget,
  type PlaybackScheduledPayload,
} from "./playback-rpc.js";

/**
 * Default avatar-worker participant identity. Matches the Python worker's
 * identity default (`DEFAULT_AVATAR_IDENTITY` in
 * `livekit/plugins/lingospeak/avatar.py`), which publishes the avatar
 * video + audio tracks. The literal is duplicated across runtimes; keep
 * the two in step. Override with `hosted-render-publisher` or any other
 * deployment's worker identity.
 */
export const DEFAULT_DESTINATION_IDENTITY = "lingospeak-avatar";

interface StreamWriterLike {
  close(): Promise<void>;
}

const WRITER_CLEAR_TIMEOUT_MS = 5000;

/**
 * Bound for one frame capture inside `pushPcm()`, mirroring the Python
 * generator's bounded engine feed (PR19): aligned with the Python
 * default io timeout (10 s) because a legitimate first capture also
 * carries the SDK start wait, which can be slow without being wedged.
 * A wedged capture must fail into the push error path (reset +
 * interrupt) instead of stalling the sender queue, and with it every
 * queued flush/clear, forever.
 */
const CAPTURE_TIMEOUT_MS = 10_000;

function readStreamWriter(output: DataStreamAudioOutput): StreamWriterLike | undefined {
  // SDK 1.11.0 keeps the writer in a private-by-convention field that
  // flush() clears asynchronously; reading it is the only way to wait
  // for that clearing. A renamed field reads as undefined and the
  // caller degrades to plain flush() behaviour.
  const holder = output as unknown as { streamWriter?: StreamWriterLike };
  return holder.streamWriter;
}

function snapshotPcmSamples(samples: PcmSamples): PcmSamples {
  if (Buffer.isBuffer(samples)) {
    return Uint8Array.from(samples);
  }
  if (
    samples instanceof Int16Array ||
    samples instanceof Float32Array ||
    samples instanceof Float64Array ||
    samples instanceof Uint8Array
  ) {
    return samples.slice();
  }
  return samples;
}

export interface PushPcmOptions {
  /** Interleaved channel count: 1 (default) or 2. Channels stay on the wire. */
  numChannels?: number;
}

/**
 * Returns the given ICE servers with every TLS TURN (`turns:`) URL
 * removed, mirroring `filter_non_tls_ice_servers` in the Python
 * package. STUN and TURN over UDP or TCP URLs keep their server,
 * credentials and order; a server left with no URLs is dropped. The
 * input servers are not mutated.
 */
export function filterNonTlsIceServers(
  iceServers: readonly IceServer[],
): IceServer[] {
  const filtered: IceServer[] = [];
  for (const server of iceServers) {
    const urls = server.urls.filter(
      (url) => !url.trim().toLowerCase().startsWith("turns:"),
    );
    if (urls.length > 0) {
      filtered.push(
        new IceServer({
          urls,
          username: server.username,
          password: server.password,
        }),
      );
    }
  }
  return filtered;
}

/**
 * Builds an RTC configuration whose ICE servers exclude TLS TURN,
 * mirroring `non_tls_rtc_config` in the Python package. This sender
 * never connects a room itself: pass the result as `rtcConfig` when
 * connecting the room given to this session (or to the framework
 * connect call that creates it), with the deployment's advertised
 * ICE server list as the input. Without this opt-in the room connects
 * with no explicit RTC configuration, so the advertised servers
 * apply unchanged. Throws when no non-TLS server remains: an empty
 * ICE server list falls back to the servers the SFU advertises,
 * TLS TURN included, so returning one would silently undo the
 * exclusion. The returned configuration gathers ICE continually
 * (`GATHER_CONTINUALLY`) over all transports (`TRANSPORT_ALL`) with
 * the filtered servers.
 */
export function nonTlsRtcConfig(
  iceServers: readonly IceServer[],
): RtcConfiguration {
  const filtered = filterNonTlsIceServers(iceServers);
  if (filtered.length === 0) {
    throw new Error(
      "no non-TLS ICE servers: iceServers must keep at least one " +
        "STUN or TURN (UDP/TCP) server",
    );
  }
  return {
    iceTransportType: IceTransportType.TRANSPORT_ALL,
    continualGatheringPolicy: ContinualGatheringPolicy.GATHER_CONTINUALLY,
    iceServers: filtered,
  };
}

function logSetStateFailure(
  state: AvatarState,
  destinationIdentity: string,
  detail: string,
): void {
  try {
    log().debug(
      `lingospeak datastream set_state ${state} to ${destinationIdentity} ${detail}; retries on the next state change`,
    );
  } catch {
    // No logger initialized in this process; the retry still happens.
  }
}

function pushedDurationSeconds(
  output: DataStreamAudioOutput,
): number | undefined {
  const holder = output as unknown as Record<string, unknown>;
  const value = holder.pushedDuration;
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : undefined;
}

export interface LingospeakAvatarSessionOptions {
  /** Remote avatar worker participant identity. Default: `lingospeak-avatar`. */
  destinationIdentity?: string;
  /**
   * Sample rate declared to the output constructor: an integer from
   * 1 to 384000 (the constructor throws a `RangeError` otherwise).
   * Default: undefined. When omitted, each segment's stream
   * attributes still carry the frames' own rate
   * (`DataStreamAudioOutput.captureFrame` uses `frame.sampleRate`).
   */
  sampleRate?: number;
  /**
   * Defer the `playbackStarted` event until the worker invokes the
   * `lk.playback_started` RPC (real playout timing). Default `true`,
   * mirroring the Python sender in `livekit-plugins-lingospeak`
   * (`LingospeakAvatarSession.create_audio_output`).
   */
  waitPlaybackStart?: boolean;
  /**
   * Remote track kind to wait for before streaming starts.
   * Default `TrackKind.KIND_VIDEO` (both the Python worker and the
   * hosted-render publisher publish video first). Pass `null` to stream as
   * soon as the participant joins.
   */
  waitRemoteTrack?: TrackKind | null;
  /**
   * Preset sender identity. Audio is always sent from the room's local
   * participant, so a preset that differs from
   * `room.localParticipant.identity` is rejected once that identity is
   * known: at output build or `start()` on a connected room, and at the
   * first send otherwise. A room that has not connected yet has no
   * local identity to compare against, so the check defers instead of
   * false-rejecting, mirroring the Python sender binding check whose
   * agent identity is known before connect. Omit to bind structurally
   * to the local participant.
   */
  senderIdentity?: string;
  /**
   * Longest accepted segment in seconds (default 120, mirroring Python
   * `max_segment_seconds`). A push or captured frame that would take
   * the current segment past the cap is dropped without sending and
   * interrupts the open segment when one is open, like the Python
   * generator; a dropped push resolves rather than rejects. `0`
   * disables the cap.
   */
  maxSegmentSeconds?: number;
  /**
   * Customer-playback sink: called with each accepted
   * `lingospeak.playback_scheduled` payload from the destination
   * worker, in wire order. `playAtMs` is the absolute epoch time to
   * play that frame's samples, `samplesPerFrame` the slice length at
   * `sampleRate`. When omitted the scheduled handler still registers
   * and validates, and accepted payloads are dropped. Callback
   * exceptions are caught, logged at warning and dropped (ordering
   * already advanced), mirroring the Python sender.
   */
  onPlaybackScheduled?: (event: PlaybackScheduledPayload) => void;
}

/**
 * Sender-only avatar session: wires an `AgentSession`'s audio output to a
 * `DataStreamAudioOutput` addressed to the remote avatar worker over the
 * standard LiveKit DataStream + RPC wire protocol (`src/constants.ts`).
 * No private transport, no Node-side renderer. Rendering stays in the
 * remote (Python) worker.
 *
 * API basis, `@livekit/agents` 1.11.0:
 * - Base contract `dist/voice/avatar/avatar_session.d.ts`: subclasses
 *   call `super.start(agentSession, room)` first; `waitForJoin()` waits
 *   for the `avatarIdentity` participant and its video track publication;
 *   `aclose()` removes the avatar participant via the server API when
 *   running inside a job context and rolls back base listener state.
 * - The base `start()` does **not** assign the audio output (unlike the
 *   Python base). The canonical Node pattern (the SDK's own inference
 *   avatar session, `dist/inference/avatar.js` in 1.11.0) assigns
 *   `agentSession.output.audio = new DataStreamAudioOutput({...})`
 *   inside the subclass `start()`. This class does the same.
 * - `DataStreamAudioOutputOptions` (`dist/voice/avatar/datastream_io.d.ts`)
 *   has `room`, `destinationIdentity`, `sampleRate`, `waitRemoteTrack`,
 *   `waitPlaybackStart`. It has no `clearBufferTimeout` option (that is
 *   Python-only in 1.9.2); none is invented here.
 * - Playback RPC registration in 1.11.0 is process-global (see
 *   `src/playback-rpc.ts`), so `createAudioOutput` also registers the
 *   `lk.playback_started` / `lk.playback_finished` handlers directly
 *   on each room. Without that, a same-process rejoin streams audio
 *   but never receives playback events.
 * - `createAudioOutput` registers the `lingospeak.playback_scheduled`
 *   handler on each room too, against a composite target that
 *   forwards started and finished to the output and accepted
 *   schedules to the `onPlaybackScheduled` option when present.
 *   Scheduling is receive-only here: nothing in this path touches
 *   the segment queue or the stream writer. Creating a replacement
 *   output clears every previous output's scheduled registration,
 *   as do `detachFromAgentSession()` and `aclose()`.
 */
export class LingospeakAvatarSession extends AvatarSession {
  readonly #destinationIdentity: string;
  readonly #sampleRate: number | undefined;
  readonly #waitPlaybackStart: boolean;
  readonly #waitRemoteTrack: TrackKind | null;
  readonly #senderIdentity: string | undefined;
  readonly #maxSegmentSeconds: number;
  #segmentPushedFrames = 0;
  #presetRoom: Room | null = null;
  readonly #onPlaybackScheduled: ((event: PlaybackScheduledPayload) => void) | null;
  #agentSession: AgentSession | null = null;
  #audioOutput: DataStreamAudioOutput | null = null;
  #started = false;
  #pcmBuffer = new PcmSegmentBuffer();
  #segmentRate: number | null = null;
  #segmentChannels: number | null = null;
  #segmentOpen = false;
  #segmentOrdinal = 0;
  #finishedSegmentOrdinal = 0;
  #inflightCaptures = 0;
  // Bumped by every segment-tracking reset, mirroring the Python
  // generator's epoch: a capture that settles after a reset belongs to
  // the discarded segment and must not reopen tracking for it.
  #segmentEpoch = 0;
  #queue: Promise<void> = Promise.resolve();
  #lastHeardMs = 0;
  readonly #playbackFinishedHandlers = new Map<
    DataStreamAudioOutput,
    (event: PlaybackFinishedEvent) => void
  >();
  readonly #scheduledClearers = new Map<DataStreamAudioOutput, () => void>();
  #senderRoom: Room | null = null;
  #senderAttached = false;
  #wiredAgentSession: AgentSession | null = null;
  #userState: UserState = "listening";
  #agentState: AgentState = "initializing";
  #desiredState: AvatarState = "idle";
  #sentState: AvatarState = "idle";
  #senderDrainRunning = false;
  #senderGeneration = 0;
  #desiredStateVersion = 0;
  readonly #onUserStateChanged = (event: UserStateChangedEvent): void => {
    this.#userState = event.newState;
    this.#applyWiredState();
  };
  readonly #onAgentStateChanged = (event: AgentStateChangedEvent): void => {
    this.#agentState = event.newState;
    this.#applyWiredState();
  };

  /**
   * Creates a sender session. Every option is optional; see
   * `LingospeakAvatarSessionOptions` for each default. Throws a
   * `RangeError` when `sampleRate` is given and is not an integer from
   * 1 to 384000, or when `maxSegmentSeconds` is given and is not a
   * finite number >= 0.
   */
  constructor(options: LingospeakAvatarSessionOptions = {}) {
    super();
    this.#destinationIdentity =
      options.destinationIdentity ?? DEFAULT_DESTINATION_IDENTITY;
    this.#sampleRate =
      options.sampleRate === undefined
        ? undefined
        : validateSampleRate(options.sampleRate);
    this.#waitPlaybackStart = options.waitPlaybackStart ?? true;
    this.#waitRemoteTrack = options.waitRemoteTrack ?? TrackKind.KIND_VIDEO;
    this.#senderIdentity = options.senderIdentity;
    const maxSegmentSeconds = options.maxSegmentSeconds ?? 120;
    if (
      typeof maxSegmentSeconds !== "number" ||
      !Number.isFinite(maxSegmentSeconds) ||
      maxSegmentSeconds < 0
    ) {
      throw new RangeError(
        `maxSegmentSeconds must be a finite number >= 0, got ${String(maxSegmentSeconds)}`,
      );
    }
    this.#maxSegmentSeconds = maxSegmentSeconds;
    this.#onPlaybackScheduled = options.onPlaybackScheduled ?? null;
  }

  /** Participant identity audio is addressed to: the configured `destinationIdentity`, or `lingospeak-avatar` by default. */
  override get avatarIdentity(): string {
    return this.#destinationIdentity;
  }

  /** Provider name reported to the base class: always `lingospeak`. */
  override get provider(): string {
    return "lingospeak";
  }

  /** The output wired by `start()`, or `null` before start / after `aclose()`. */
  get audioOutput(): DataStreamAudioOutput | null {
    return this.#audioOutput;
  }

  #requireBoundSender(room: Room | null | undefined): void {
    if (this.#senderIdentity === undefined) {
      return;
    }
    const localIdentity = room?.localParticipant?.identity;
    if (localIdentity !== undefined && localIdentity !== this.#senderIdentity) {
      throw new Error(
        `senderIdentity ${JSON.stringify(this.#senderIdentity)} does not match ` +
          `the room local participant identity (${JSON.stringify(localIdentity)}): ` +
          "audio is sent only from the local participant",
      );
    }
  }

  /**
   * Played duration reported by the worker's most recent
   * `playbackFinished` event, in milliseconds (0 until the first one).
   * `clear()` never updates it: a sender cannot know heard audio
   * synchronously, so the value arrives with the worker's finish RPC.
   */
  get lastHeardMs(): number {
    return this.#lastHeardMs;
  }

  /**
   * Builds the sender output for a room. Mirrors the Python
   * `create_audio_output`. Registers this session's playback and
   * customer-playback schedule handlers on the room and clears every
   * earlier output's schedule registration. Throws if a preset
   * `senderIdentity` differs from the room's local participant
   * identity once that identity is known. Framework frames captured
   * on the output are rate-checked (1000 to 384000); on the output
   * wired by `start()` they also count toward the segment cap.
   */
  createAudioOutput(room: Room): DataStreamAudioOutput {
    this.#requireBoundSender(room);
    this.#presetRoom = room;
    const output = new DataStreamAudioOutput({
      room,
      destinationIdentity: this.#destinationIdentity,
      sampleRate: this.#sampleRate,
      waitRemoteTrack: this.#waitRemoteTrack ?? undefined,
      waitPlaybackStart: this.#waitPlaybackStart,
    });
    this.#clearScheduledOutputs();
    const scheduledCallback: {
      current: ((event: PlaybackScheduledPayload) => void) | null;
    } = { current: this.#onPlaybackScheduled };
    const target: PlaybackRpcTarget = {
      onPlaybackStarted: (createdAt) => output.onPlaybackStarted(createdAt),
      onPlaybackFinished: (event) => output.onPlaybackFinished(event),
      onPlaybackScheduled: (event) => scheduledCallback.current?.(event),
    };
    const clearScheduled = registerPlaybackRpcHandlers(
      room,
      target,
      this.#destinationIdentity,
      this.#waitPlaybackStart,
      () => pushedDurationSeconds(output),
      () => {
        if (
          output === this.#audioOutput &&
          this.#finishedSegmentOrdinal < this.#segmentOrdinal
        ) {
          this.#finishedSegmentOrdinal += 1;
        }
      },
    );
    this.#scheduledClearers.set(output, () => {
      scheduledCallback.current = null;
      clearScheduled();
    });
    const onPlaybackFinished = (event: PlaybackFinishedEvent): void => {
      if (output !== this.#audioOutput) {
        return;
      }
      this.#lastHeardMs = Math.round(event.playbackPosition * 1000);
      this.#finishedSegmentOrdinal += 1;
      if (
        event.interrupted &&
        this.#finishedSegmentOrdinal === this.#segmentOrdinal
      ) {
        this.#resetSegmentTracking();
      }
      this.#emitPlayback("playbackFinished", event);
    };
    this.#playbackFinishedHandlers.set(output, onPlaybackFinished);
    output.on("playbackFinished", onPlaybackFinished);
    output.on("playbackStarted", (event: PlaybackStartedEvent) => {
      if (output === this.#audioOutput) {
        this.#emitPlayback("playbackStarted", event);
      }
    });
    const captureFrame = output.captureFrame.bind(output);
    output.captureFrame = async (frame) => {
      validateSampleRate(frame.sampleRate, "sampleRate", 1000);
      this.#requireBoundSender(this.#presetRoom);
      const counted = output === this.#audioOutput;
      const captureEpoch = this.#segmentEpoch;
      if (counted) {
        const wasOpen = this.#segmentOpen;
        if (
          this.#maxSegmentSeconds > 0 &&
          this.#segmentPushedFrames + frame.samplesPerChannel >
            this.#maxSegmentSeconds * frame.sampleRate
        ) {
          this.#resetSegmentTracking();
          if (wasOpen) {
            try {
              output.clearBuffer();
            } catch {
              // Interruption is best effort, like the Python generator cap.
            }
            try {
              await this.#flushAndAwaitClose(output);
            } catch {
              // Interruption is best effort, like the Python generator cap.
            }
          }
          return;
        }
        this.#inflightCaptures += 1;
      }
      try {
        await captureFrame(frame);
        if (counted && captureEpoch === this.#segmentEpoch) {
          this.#segmentRate = frame.sampleRate;
          this.#segmentChannels = frame.channels;
          this.#markSegmentOpen();
          this.#segmentPushedFrames += frame.samplesPerChannel;
        } else if (
          counted &&
          captureEpoch !== this.#segmentEpoch &&
          !this.#segmentOpen &&
          readStreamWriter(output) !== undefined
        ) {
          // Stale settle: this capture belonged to a segment a reset
          // already discarded (epoch guard above), but the SDK capture
          // may have (re)created the stream writer and written the
          // discarded frame after that reset flushed — an orphan wire
          // stream no tracked segment owns. Python PR19 marks the
          // engine broken on timeout so no late write can land; the
          // sender equivalent is to discard the orphan stream
          // worker-side (`lk.clear_buffer` — closing alone would end
          // the stream as a normally completed segment and deliver
          // the discarded frame) and close the writer here,
          // synchronously ahead of any new capture marking a segment
          // open (skipped when one has). Best effort: the close wait
          // is bounded, and a wedged close surfaces on the next
          // push/flush writer wait instead.
          try {
            output.clearBuffer();
          } catch {
            // Best effort discard; the close below still bounds the orphan.
          }
          try {
            await this.#flushAndAwaitClose(output);
          } catch {
            // Best effort orphan close; see above.
          }
        }
      } finally {
        if (counted) {
          this.#inflightCaptures -= 1;
        }
      }
    };
    const flush = output.flush.bind(output);
    output.flush = () => {
      if (output === this.#audioOutput) {
        this.#resetSegmentTracking();
      }
      flush();
    };
    return output;
  }

  /**
   * Sends raw PCM to the started avatar as one segment. Accepts
   * `Int16Array`, `Float32Array`, `Float64Array`, or `Uint8Array`
   * little-endian int16 bytes (including `Buffer`) at any chunking:
   * trailing odd bytes and partial multi-channel frames carry to the
   * next call and drop at `flushSegment()`. Channels are preserved on
   * the wire and the rate is carried in the stream attributes; the
   * worker resamples and downmixes. The sample rate and channel count
   * must stay constant within a segment. Calls are serialized with
   * `flushSegment()` on one queue, so pipelined segments keep order.
   * Rejects before `start()`, with a `RangeError` for an invalid
   * rate or channel count and a `TypeError` for unsupported sample
   * types; a rejected push captures nothing.
   */
  pushPcm(
    samples: Int16Array | Float32Array | Float64Array | Uint8Array,
    sampleRate: number,
    options?: PushPcmOptions,
  ): Promise<void> {
    const snapshot = snapshotPcmSamples(samples);
    const snapshotOptions =
      options?.numChannels === undefined
        ? undefined
        : { numChannels: options.numChannels };
    return this.#enqueue(() => this.#pushPcm(snapshot, sampleRate, snapshotOptions));
  }

  /**
   * Ends the current PCM segment. With no open segment this is a
   * no-op and never synthesizes a segment. Rejects before `start()`.
   */
  flushSegment(): Promise<void> {
    return this.#enqueue(() => this.#flushSegment());
  }

  /**
   * Interrupts the open segment: drops its buffered and unsent audio
   * at the worker (`lk.clear_buffer` to the destination identity only)
   * and flushes locally, so the next push opens a fresh segment
   * instead of landing in the discarded stream. The returned promise
   * resolves once that discarded writer's close has completed, so a
   * capture issued right after `await clear()` opens a fresh segment.
   * Heard audio is still never reported synchronously: the heard
   * duration arrives on the output's `playbackFinished` event and in
   * `lastHeardMs` when the worker reports it. A flushed segment whose
   * finish has not arrived yet is interrupted too, like Python. With
   * no open or flushed-pending segment it sends no RPC, but held
   * partial-frame bytes are still dropped.
   * In-flight framework captures settle before the open check, so a
   * clear racing a first frame still interrupts that segment. If a
   * capture never settles within the bound, the segment is interrupted
   * anyway and the promise then rejects with the settle timeout, like
   * the Python generator's wedged-feed interrupt (PR19/PR87). With no
   * tracked segment open (a wedged first frame) but a writer present,
   * the interrupt still goes on the wire (`lk.clear_buffer`) before
   * the flush; a capture abandoned before its first write sends
   * `clearBuffer` when it settles stale, so its late-created stream
   * is discarded worker-side rather than delivered. Throws
   * synchronously before `start()`. Serialized with `pushPcm()` /
   * `flushSegment()` on one queue.
   */
  clear(): Promise<void> {
    this.#requireStartedOutput("clear");
    return this.#enqueue(async () => {
      await this.#clearSegmentNow();
    });
  }

  async #clearSegmentNow(): Promise<void> {
    let settleError: unknown;
    let didSettleFail = false;
    try {
      await this.#waitForCapturesToSettle();
    } catch (error) {
      // A capture that never settles must not save the segment: the
      // Python interrupt paths (PR19 feed failure, PR87 clear) drop to
      // the interrupted end without waiting for in-flight work. Land
      // the interrupt below, then surface the timeout.
      settleError = error;
      didSettleFail = true;
    }
    const wasOpen = this.#segmentOpen;
    const flushedPending =
      this.#finishedSegmentOrdinal < this.#segmentOrdinal;
    this.#resetSegmentTracking();
    const output = this.#audioOutput;
    if (!wasOpen && !flushedPending) {
      if (!didSettleFail) {
        return;
      }
      // No tracked segment was open (a wedged first frame never
      // opened tracking), but a present writer means a worker-visible
      // stream already exists (the capture wedged at the write, after
      // stream creation): interrupt it on the wire before flushing,
      // mirroring the open-segment path, so the discarded audio never
      // plays. A capture wedged before its first write has no writer
      // yet; its stale settle sends the clearBuffer when the stream
      // lands. The settle timeout must not be swallowed either way.
      if (output !== null && readStreamWriter(output) !== undefined) {
        try {
          output.clearBuffer();
        } catch {
          // The settle timeout below is the error this path surfaces;
          // the flush still runs.
        }
        try {
          await this.#flushAndAwaitClose(output);
        } catch {
          // The settle timeout below is the error this path surfaces.
        }
      }
      throw settleError;
    }
    if (output === null) {
      if (didSettleFail) {
        throw settleError;
      }
      return;
    }
    let thrown: unknown;
    let didThrow = false;
    try {
      output.clearBuffer();
    } catch (error) {
      thrown = error;
      didThrow = true;
    }
    let flushError: unknown;
    let didFlushFail = false;
    try {
      await this.#flushAndAwaitClose(output);
    } catch (error) {
      flushError = error;
      didFlushFail = true;
    }
    // Error precedence when several steps fail: the settle timeout
    // first, then the synchronous clearBuffer throw, then the
    // flush/close failure, chained as the cause of whichever error
    // surfaces. A lone flush failure still throws.
    if (didSettleFail) {
      throw settleError instanceof Error && didFlushFail
        ? new Error(settleError.message, { cause: flushError })
        : settleError;
    }
    if (didThrow) {
      throw thrown instanceof Error && didFlushFail
        ? new Error(thrown.message, { cause: flushError })
        : thrown;
    }
    if (didFlushFail) {
      throw flushError;
    }
  }

  #emitPlayback(
    event: "playbackStarted" | "playbackFinished",
    payload: PlaybackStartedEvent | PlaybackFinishedEvent,
  ): void {
    const emitter = this as unknown as {
      emit(name: string, data: unknown): boolean;
    };
    emitter.emit(event, payload);
  }

  #markSegmentOpen(): void {
    if (!this.#segmentOpen) {
      this.#segmentOrdinal += 1;
    }
    this.#segmentOpen = true;
  }

  async #waitForCapturesToSettle(): Promise<void> {
    const deadlineMs = Date.now() + WRITER_CLEAR_TIMEOUT_MS;
    for (;;) {
      if (this.#inflightCaptures === 0) {
        return;
      }
      if (Date.now() >= deadlineMs) {
        throw new Error(
          `timed out after ${WRITER_CLEAR_TIMEOUT_MS} ms waiting for in-flight captures to settle before clear()`,
        );
      }
      const yielded = Promise.withResolvers<void>();
      setImmediate(yielded.resolve);
      await yielded.promise;
    }
  }

  /**
   * Sets the avatar listening state, sent to the worker by the
   * `lingospeak.set_state` RPC addressed to the destination identity,
   * only on change from the last acknowledged state. A failed send
   * (error or a `"reject"` response) is debug-logged, keeps the state
   * unsent, and retries on the next `setState()` or wired state
   * change; nothing is thrown back into the AgentSession. The RPC
   * goes out immediately even while speech is in progress: deferring
   * `listening` during speech is the worker's job, not the sender's.
   * Throws synchronously for an unknown state, and before `start()`
   * or `attachToAgentSession()`. Mirrors the Python sender mode.
   */
  setState(state: AvatarState): void {
    if (this.#senderRoom === null) {
      throw new Error(
        "LingospeakAvatarSession is not started: call start() before " +
          "setState, or attachToAgentSession() in datastream sender mode",
      );
    }
    if (state !== "idle" && state !== "listening" && state !== "thinking") {
      throw new Error(
        `unknown avatar state ${JSON.stringify(state)}: expected one of ` +
          `'idle', 'listening', 'thinking'`,
      );
    }
    this.#queueSenderState(state);
  }

  /**
   * Wires this datastream sender to an AgentSession's state events
   * without `start()`, for deployments that create the audio output
   * with `createAudioOutput(room)` themselves while the worker runs
   * apart from the agent. User and agent state events map exactly as
   * in `start()` (user speaking means listening, agent thinking
   * means thinking, otherwise idle) and are sent by
   * `lingospeak.set_state` RPC, only on change. Throws if this
   * session was already `start()`ed (its events are wired) or is
   * already attached; symmetrically, `start()` throws
   * already-attached while an attach is live. Mirrors the Python
   * `attach_to_agent_session`.
   */
  attachToAgentSession(agentSession: AgentSession, room: Room): void {
    if (this.#started) {
      throw new Error(
        "LingospeakAvatarSession was already started: its agent state " +
          "events are wired, attachToAgentSession is for datastream " +
          "sender mode only",
      );
    }
    if (this.#senderAttached) {
      throw new Error(
        "LingospeakAvatarSession is already attached to an agent " +
          "session in datastream sender mode",
      );
    }
    this.#senderRoom = room;
    this.#senderAttached = true;
    this.#wireAgentStateEvents(agentSession);
  }

  /**
   * Unwires the AgentSession state events. In datastream sender mode
   * (`attachToAgentSession()`) it also drops the sender room and
   * resets the desired/sent state to idle, so a later attach to a
   * new room sends its state afresh; `setState()` throws not-started
   * again meanwhile. After `start()` only the wiring is removed;
   * manual `setState()` keeps working against the start room,
   * mirroring the Python session. In both modes detach also clears
   * every created output's scheduled callback and registration
   * (mirroring the Python sender output clearing), so schedules
   * addressed to this session afterwards reject.
   */
  detachFromAgentSession(): void {
    this.#unwireAgentStateEvents();
    this.#clearScheduledOutputs();
    if (this.#senderAttached) {
      this.#senderAttached = false;
      this.#senderRoom = null;
      this.#resetSenderStates();
    }
  }

  /**
   * Clears the scheduled callback and registration of every output
   * this session created, mirroring the Python `_clear_sender_output`:
   * the callback is dropped, the scheduled RPC method is
   * unregistered, late room connects cannot re-register, and later
   * invokes of a captured handler reject. Called on detach,
   * `aclose()`, and when `createAudioOutput` replaces earlier outputs.
   */
  #clearScheduledOutputs(): void {
    const clearers = [...this.#scheduledClearers.values()];
    this.#scheduledClearers.clear();
    for (const clearScheduled of clearers) {
      clearScheduled();
    }
  }

  #resetSenderStates(): void {
    this.#desiredState = "idle";
    this.#sentState = "idle";
    this.#senderGeneration += 1;
  }

  #queueSenderState(state: AvatarState): void {
    this.#desiredState = state;
    this.#desiredStateVersion += 1;
    this.#ensureSenderDrain();
  }

  #ensureSenderDrain(): void {
    if (this.#senderDrainRunning) {
      return;
    }
    if (this.#senderRoom === null || this.#desiredState === this.#sentState) {
      return;
    }
    this.#senderDrainRunning = true;
    void this.#drainSenderState();
  }

  async #drainSenderState(): Promise<void> {
    let attemptedVersion = this.#desiredStateVersion;
    let attemptedGeneration = this.#senderGeneration;
    try {
      while (
        this.#senderRoom !== null &&
        this.#desiredState !== this.#sentState
      ) {
        const state = this.#desiredState;
        const room = this.#senderRoom;
        attemptedVersion = this.#desiredStateVersion;
        attemptedGeneration = this.#senderGeneration;
        let result: string;
        try {
          const localParticipant = room.localParticipant;
          if (localParticipant === undefined) {
            throw new Error("room has no local participant");
          }
          result = await localParticipant.performRpc({
            destinationIdentity: this.#destinationIdentity,
            method: RPC_SET_STATE,
            payload: state,
            responseTimeout: 5000,
          });
        } catch (error) {
          logSetStateFailure(
            state,
            this.#destinationIdentity,
            `failed: ${error instanceof Error ? error.message : String(error)}`,
          );
          break;
        }
        if (result !== "ok") {
          logSetStateFailure(state, this.#destinationIdentity, "rejected");
          break;
        }
        if (this.#senderGeneration === attemptedGeneration) {
          this.#sentState = state;
        }
      }
    } finally {
      this.#senderDrainRunning = false;
      if (
        this.#senderRoom !== null &&
        this.#desiredState !== this.#sentState &&
        (this.#desiredStateVersion !== attemptedVersion ||
          this.#senderGeneration !== attemptedGeneration)
      ) {
        this.#ensureSenderDrain();
      }
    }
  }

  #desiredWiredState(): AvatarState {
    if (this.#userState === "speaking") {
      return "listening";
    }
    if (this.#agentState === "thinking") {
      return "thinking";
    }
    return "idle";
  }

  #applyWiredState(): void {
    if (this.#senderRoom !== null) {
      this.#queueSenderState(this.#desiredWiredState());
    }
  }

  #wireAgentStateEvents(agentSession: AgentSession): void {
    this.#wiredAgentSession = agentSession;
    this.#userState = agentSession.userState || "listening";
    this.#agentState = agentSession.agentState || "initializing";
    agentSession.on(
      AgentSessionEventTypes.UserStateChanged,
      this.#onUserStateChanged,
    );
    agentSession.on(
      AgentSessionEventTypes.AgentStateChanged,
      this.#onAgentStateChanged,
    );
    this.#applyWiredState();
  }

  #unwireAgentStateEvents(): void {
    const agentSession = this.#wiredAgentSession;
    if (agentSession === null) {
      return;
    }
    this.#wiredAgentSession = null;
    try {
      agentSession.off(
        AgentSessionEventTypes.UserStateChanged,
        this.#onUserStateChanged,
      );
    } catch {
      // Listener removal is best-effort, mirroring the Python unwire.
    }
    try {
      agentSession.off(
        AgentSessionEventTypes.AgentStateChanged,
        this.#onAgentStateChanged,
      );
    } catch {
      // Listener removal is best-effort, mirroring the Python unwire.
    }
  }

  #enqueue(operation: () => Promise<void>): Promise<void> {
    const run = this.#queue.then(operation);
    this.#queue = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  #requireStartedOutput(
    method: "pushPcm" | "flushSegment" | "clear",
  ): DataStreamAudioOutput {
    if (this.#audioOutput === null) {
      throw new Error(
        `LingospeakAvatarSession is not started: call start() before ${method}`,
      );
    }
    return this.#audioOutput;
  }

  async #pushPcm(
    samples: PcmSamples,
    sampleRate: number,
    options?: PushPcmOptions,
  ): Promise<void> {
    const output = this.#requireStartedOutput("pushPcm");
    const rate = validateSampleRate(sampleRate);
    const numChannels = validateNumChannels(
      options?.numChannels === undefined ? 1 : options.numChannels,
    );
    const carryBefore = this.#pcmBuffer.snapshotCarry();
    let usable: Int16Array;
    try {
      usable = this.#pcmBuffer.push(samples, numChannels);
    } catch (error) {
      this.#pcmBuffer.restoreCarry(carryBefore);
      throw error;
    }
    if (usable.length === 0) {
      return;
    }
    if (this.#segmentOpen && this.#segmentRate !== null && rate !== this.#segmentRate) {
      this.#pcmBuffer.restoreCarry(carryBefore);
      throw new Error(
        `sampleRate must stay constant within a segment: segment started at ` +
          `${this.#segmentRate} Hz, got ${rate} Hz; call flushSegment() before changing the rate`,
      );
    }
    if (
      this.#segmentOpen &&
      this.#segmentChannels !== null &&
      numChannels !== this.#segmentChannels
    ) {
      this.#pcmBuffer.restoreCarry(carryBefore);
      throw new Error(
        `numChannels must stay constant within a segment: segment started at ` +
          `${this.#segmentChannels} channel(s), got ${numChannels}; call flushSegment() before changing the channel count`,
      );
    }
    this.#requireBoundSender(this.#presetRoom);
    if (
      this.#maxSegmentSeconds > 0 &&
      this.#segmentPushedFrames + usable.length / numChannels >
        this.#maxSegmentSeconds * rate
    ) {
      const wasOpen = this.#segmentOpen;
      this.#resetSegmentTracking();
      if (wasOpen) {
        try {
          output.clearBuffer();
        } catch {
          // Interruption is best effort, like the Python generator cap.
        }
        try {
          await this.#flushAndAwaitClose(output);
        } catch {
          // Interruption is best effort, like the Python generator cap.
        }
      }
      return;
    }
    if (!this.#segmentOpen && readStreamWriter(output) !== undefined) {
      try {
        await this.#awaitWriterCleared(output);
      } catch (error) {
        this.#pcmBuffer.restoreCarry(carryBefore);
        // The writer that never cleared may be an orphan an abandoned
        // capture opened: try to close it before surfacing so it does
        // not persist across later pushes.
        try {
          await this.#flushAndAwaitClose(output);
        } catch {
          // The original writer-clear error is the one to surface.
        }
        throw error;
      }
    }
    try {
      for (const frame of chunkToFrames(usable, rate, numChannels)) {
        await this.#captureFrameWithTimeout(output, frame);
      }
    } catch (error) {
      this.#resetSegmentTracking();
      try {
        output.clearBuffer();
      } catch {
        // The original capture error is the one to surface.
      }
      try {
        await this.#flushAndAwaitClose(output);
      } catch {
        // The original capture error is the one to surface.
      }
      throw error;
    }
    this.#segmentRate = rate;
    this.#segmentChannels = numChannels;
    this.#markSegmentOpen();
    this.#segmentPushedFrames += usable.length / numChannels;
  }

  async #flushSegment(): Promise<void> {
    const output = this.#requireStartedOutput("flushSegment");
    const wasOpen = this.#segmentOpen;
    const hadWriter = readStreamWriter(output) !== undefined;
    this.#resetSegmentTracking();
    if (wasOpen) {
      await this.#flushAndAwaitClose(output);
    } else if (hadWriter) {
      await this.#awaitWriterCleared(output);
    }
  }

  async #flushAndAwaitClose(output: DataStreamAudioOutput): Promise<void> {
    const writer = readStreamWriter(output);
    if (writer === undefined) {
      output.flush();
      return;
    }
    // The SDK attaches only .finally() to the close promise in flush()
    // and discards the derived promise, so a rejecting close (failed
    // sink close, write-errored stream) would reject unhandled and
    // crash Node. Wrap close() so the promise the SDK sees never
    // rejects, remember the failure, and surface it below instead.
    let closeError: unknown;
    let hasCloseError = false;
    const originalClose = writer.close.bind(writer);
    let settledClose: Promise<void> | undefined;
    writer.close = () => {
      settledClose ??= originalClose().then(
        () => undefined,
        (error: unknown) => {
          hasCloseError = true;
          closeError = error;
        },
      );
      return settledClose;
    };
    try {
      output.flush();
    } finally {
      writer.close = originalClose;
    }
    await this.#awaitWriterCleared(output);
    if (output === this.#audioOutput) {
      this.#resetSegmentTracking();
    }
    if (hasCloseError) {
      throw closeError;
    }
  }

  /**
   * Waits until the SDK clears its stream writer after `flush()`.
   * The writer must not be closed a second time here: the real
   * rtc-node writer delegates to `WritableStreamDefaultWriter.close()`,
   * and a second concurrent close rejects immediately while the first
   * is still pending, so awaiting it would not wait. Polling the
   * SDK's own clearing is the authoritative signal. Throws rather
   * than returning while a writer is still set, so a stuck close can
   * never silently merge two segments. Slice 2 `clear()` uses this
   * same helper after its `clearBuffer()` + `flush()`. The bound is a
   * wall-clock deadline, not an iteration count, so load cannot
   * shorten or stretch it.
   */
  async #awaitWriterCleared(output: DataStreamAudioOutput): Promise<void> {
    const deadlineMs = Date.now() + WRITER_CLEAR_TIMEOUT_MS;
    for (;;) {
      if (readStreamWriter(output) === undefined) {
        return;
      }
      if (Date.now() >= deadlineMs) {
        throw new Error(
          `timed out after ${WRITER_CLEAR_TIMEOUT_MS} ms waiting for the audio output stream writer to clear after flush()`,
        );
      }
      const yielded = Promise.withResolvers<void>();
      setImmediate(yielded.resolve);
      await yielded.promise;
    }
  }

  #resetSegmentTracking(): void {
    this.#segmentEpoch += 1;
    this.#pcmBuffer.reset();
    this.#segmentRate = null;
    this.#segmentChannels = null;
    this.#segmentOpen = false;
    this.#segmentPushedFrames = 0;
  }

  /**
   * Waits for the avatar participant via the base class. On timeout, the
   * error names the configured `destinationIdentity` and the identities the
   * supported publishers use, since a mismatched identity is the usual cause.
   * The timeout defaults to 30,000 ms (inherited from the base class);
   * pass `{ timeout: null }` to wait indefinitely.
   */
  override async waitForJoin(options?: {
    timeout?: number | null;
  }): Promise<void> {
    try {
      await super.waitForJoin(options);
    } catch (error) {
      if (
        error instanceof Error &&
        error.message.includes("timed out waiting for avatar participant")
      ) {
        throw new Error(
          `${error.message}: check destinationIdentity against the publisher ` +
            `publishing the avatar video (configured: ${this.#destinationIdentity}). ` +
            `The Python worker publishes as lingospeak-avatar (the default ` +
            `destinationIdentity); override it (e.g. hosted-render-publisher) ` +
            `for a hosted-render deployment.`,
          { cause: error },
        );
      }
      throw error;
    }
  }

  /**
   * Starts the session: runs the base start, builds and assigns the
   * audio output (`agentSession.output.audio`), and wires agent user
   * and agent state changes to avatar state sends. Throws when the
   * session is already started, or while an
   * `attachToAgentSession()` is live. On failure after the base
   * start, the wiring is removed and the base start is rolled back
   * before the error propagates.
   */
  override async start(agentSession: AgentSession, room: Room): Promise<void> {
    if (this.#started) {
      throw new Error("LingospeakAvatarSession.start() may only be called once");
    }
    if (this.#senderAttached) {
      throw new Error(
        "LingospeakAvatarSession is already attached to an agent " +
          "session in datastream sender mode: call " +
          "detachFromAgentSession() or aclose() before start()",
      );
    }
    await super.start(agentSession, room);
    try {
      const audioOutput = this.createAudioOutput(room);
      agentSession.output.audio = audioOutput;
      this.#agentSession = agentSession;
      this.#audioOutput = audioOutput;
      this.#senderRoom = room;
      this.#wireAgentStateEvents(agentSession);
      this.#started = true;
    } catch (error) {
      this.#unwireAgentStateEvents();
      this.#senderAttached = false;
      this.#senderRoom = null;
      this.#resetSenderStates();
      this.#started = false;
      await this._rollbackStart();
      throw error;
    }
  }

  /**
   * Waits for one `pushPcm()` frame capture, bounded by
   * `CAPTURE_TIMEOUT_MS`. On timeout the underlying capture is
   * abandoned to settle in the background (its late marking is
   * epoch-guarded in the capture wrapper) and the caller runs its
   * existing reset + interrupt error path.
   */
  async #captureFrameWithTimeout(
    output: DataStreamAudioOutput,
    frame: Parameters<DataStreamAudioOutput["captureFrame"]>[0],
  ): Promise<void> {
    const timedOut = Promise.withResolvers<never>();
    const timer = setTimeout(() => {
      timedOut.reject(
        new Error(
          `timed out after ${CAPTURE_TIMEOUT_MS} ms waiting for a frame capture to settle during pushPcm()`,
        ),
      );
    }, CAPTURE_TIMEOUT_MS);
    try {
      await Promise.race([output.captureFrame(frame), timedOut.promise]);
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Closes the session: drains queued PCM work (`pushPcm()`,
   * `flushSegment()`, `clear()`), unwires agent state events, clears
   * every created output's schedule registration, and detaches the
   * audio output only if the agent session still points at it. The
   * base close then removes the avatar participant when running
   * inside a job context. After close, `audioOutput` is `null`.
   */
  override async aclose(): Promise<void> {
    // Queued sender work drains first, mirroring the Python generator
    // `aclose()` cancelling and awaiting its background top-up task
    // (PR63 era): work queued before this call — and work queued
    // while that work drains, so the tail is re-read until it stops
    // moving — settles before teardown, instead of running against
    // the torn-down session after `aclose()` resolves. Every queued
    // operation is bounded (capture, writer-clear and settle waits),
    // so the loop settles. The in-flight sender-state drain RPC is
    // not awaited: it is generation-guarded, bounded by its RPC
    // timeout, and exits its loop once the room is dropped below.
    let tail = this.#queue;
    for (;;) {
      await tail;
      if (this.#queue === tail) {
        break;
      }
      tail = this.#queue;
    }
    this.#started = false;
    this.#unwireAgentStateEvents();
    this.#senderAttached = false;
    this.#senderRoom = null;
    this.#resetSenderStates();
    this.#resetSegmentTracking();
    for (const [finishedOutput, handler] of this.#playbackFinishedHandlers) {
      finishedOutput.off("playbackFinished", handler);
    }
    this.#playbackFinishedHandlers.clear();
    this.#clearScheduledOutputs();
    // Detach only if the session still points at our output; user code may
    // have replaced it, and that replacement is not ours to clear.
    if (
      this.#agentSession !== null &&
      this.#audioOutput !== null &&
      this.#agentSession.output.audio === this.#audioOutput
    ) {
      this.#agentSession.output.audio = null;
    }
    this.#agentSession = null;
    this.#audioOutput = null;
    await super.aclose();
  }
}
