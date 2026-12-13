import { AvatarSession, DataStreamAudioOutput } from "@livekit/agents";
import type { AgentSession } from "@livekit/agents";
import { TrackKind } from "@livekit/rtc-node";
import type { Room } from "@livekit/rtc-node";
import { registerPlaybackRpcHandlers } from "./playback-rpc.js";

/**
 * Default avatar-worker participant identity. Matches the Python worker's
 * identity default (`DEFAULT_AVATAR_IDENTITY` in
 * `livekit/plugins/lingospeak/avatar.py`), which publishes the avatar
 * video + audio tracks. The literal is duplicated across runtimes; keep
 * the two in step. Override with `hosted-render-publisher` or any other
 * deployment's worker identity.
 */
export const DEFAULT_DESTINATION_IDENTITY = "lingospeak-avatar";

export interface LingospeakAvatarSessionOptions {
  /** Remote avatar worker participant identity. Default: `lingospeak-avatar`. */
  destinationIdentity?: string;
  /**
   * Sample rate declared to the output constructor. When omitted, each
   * segment's stream attributes still carry the frames' own rate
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
 */
export class LingospeakAvatarSession extends AvatarSession {
  readonly #destinationIdentity: string;
  readonly #sampleRate: number | undefined;
  readonly #waitPlaybackStart: boolean;
  readonly #waitRemoteTrack: TrackKind | null;
  #agentSession: AgentSession | null = null;
  #audioOutput: DataStreamAudioOutput | null = null;
  #started = false;

  constructor(options: LingospeakAvatarSessionOptions = {}) {
    super();
    this.#destinationIdentity =
      options.destinationIdentity ?? DEFAULT_DESTINATION_IDENTITY;
    this.#sampleRate = options.sampleRate;
    this.#waitPlaybackStart = options.waitPlaybackStart ?? true;
    this.#waitRemoteTrack = options.waitRemoteTrack ?? TrackKind.KIND_VIDEO;
  }

  override get avatarIdentity(): string {
    return this.#destinationIdentity;
  }

  override get provider(): string {
    return "lingospeak";
  }

  /** The output wired by `start()`, or `null` before start / after `aclose()`. */
  get audioOutput(): DataStreamAudioOutput | null {
    return this.#audioOutput;
  }

  /** Builds the sender output for a room. Mirrors the Python `create_audio_output`. */
  createAudioOutput(room: Room): DataStreamAudioOutput {
    const output = new DataStreamAudioOutput({
      room,
      destinationIdentity: this.#destinationIdentity,
      sampleRate: this.#sampleRate,
      waitRemoteTrack: this.#waitRemoteTrack ?? undefined,
      waitPlaybackStart: this.#waitPlaybackStart,
    });
    registerPlaybackRpcHandlers(
      room,
      output,
      this.#destinationIdentity,
      this.#waitPlaybackStart,
    );
    return output;
  }

  /**
   * Waits for the avatar participant via the base class. On timeout, the
   * error names the configured `destinationIdentity` and the identities the
   * supported publishers use, since a mismatched identity is the usual cause.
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

  override async start(agentSession: AgentSession, room: Room): Promise<void> {
    if (this.#started) {
      throw new Error("LingospeakAvatarSession.start() may only be called once");
    }
    await super.start(agentSession, room);
    try {
      const audioOutput = this.createAudioOutput(room);
      agentSession.output.audio = audioOutput;
      this.#agentSession = agentSession;
      this.#audioOutput = audioOutput;
      this.#started = true;
    } catch (error) {
      await this._rollbackStart();
      throw error;
    }
  }

  override async aclose(): Promise<void> {
    this.#started = false;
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
