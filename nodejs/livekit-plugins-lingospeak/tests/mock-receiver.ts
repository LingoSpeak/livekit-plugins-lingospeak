/**
 * TEST-ONLY mock of the Python-side avatar receiver contract. Not shipped:
 * `tests/` is excluded from the package build (`tsconfig.build.json`).
 *
 * Mirrors `livekit-agents` 1.9.2 `DataStreamAudioReceiver`
 * (`livekit/agents/voice/avatar/_datastream_io.py` in the 1.9.2 wheel):
 * - registers a byte-stream handler on `lk.audio_stream`; each stream is
 *   one audio segment whose attributes carry `sample_rate`/`num_channels`;
 *   only streams from the expected sender participant are accepted;
 * - registers the `lk.clear_buffer` RPC: rejects other callers with
 *   `"reject"`, otherwise drops buffered audio for the open segment,
 *   discards its remaining bytes, and returns `"ok"`;
 * - notifies the sender with `lk.playback_started` (empty payload) and
 *   `lk.playback_finished` (snake_case JSON payload, `json.dumps(asdict(
 *   PlaybackFinishedEvent(...)))` shape).
 *
 * Paired with `FakeRoom`, an in-process stand-in for the `rtc-node` Room
 * surface `DataStreamAudioOutput` actually touches (`isConnected`, `on`/
 * `off`, `name`, `localParticipant.streamBytes`/`performRpc`/
 * `registerRpcMethod`, `remoteParticipants`). No server, no sockets.
 */
import { EventEmitter } from "node:events";
import { TrackKind } from "@livekit/rtc-node";
import {
  AUDIO_STREAM_TOPIC,
  RPC_CLEAR_BUFFER,
  RPC_PLAYBACK_FINISHED,
  RPC_PLAYBACK_STARTED,
  RPC_SET_STATE,
} from "../src/constants.js";

export interface RpcInvocationDataLike {
  callerIdentity: string;
  payload: string;
}

export type RpcHandlerLike = (data: RpcInvocationDataLike) => string | Promise<string>;

export interface StreamBytesOptionsLike {
  name: string;
  topic: string;
  destinationIdentities: string[];
  attributes: Record<string, string>;
}

export interface ReceivedSegment {
  name: string;
  topic: string;
  destinationIdentities: string[];
  attributes: Record<string, string>;
  chunks: Uint8Array[];
}

export function concatChunks(chunks: Uint8Array[]): Uint8Array {
  const total = chunks.reduce((sum, chunk) => sum + chunk.byteLength, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

class FakeByteStreamWriter {
  readonly chunks: Uint8Array[] = [];
  closed = false;
  discarded = false;

  constructor(
    readonly segment: ReceivedSegment,
    private readonly onClose: (writer: FakeByteStreamWriter) => void,
  ) {}

  async write(chunk: Uint8Array): Promise<void> {
    if (!this.discarded) {
      this.chunks.push(new Uint8Array(chunk));
    }
  }

  async close(): Promise<void> {
    if (this.closed) return;
    this.closed = true;
    this.onClose(this);
  }
}

export class MockAvatarReceiver {
  /** Closed, non-discarded segments in stream-close order. */
  readonly segments: ReceivedSegment[] = [];
  /** Open (not yet closed) segment writer, if any. */
  openWriter: FakeByteStreamWriter | null = null;
  clearCount = 0;
  readonly clearPayloads: string[] = [];
  clearedOpenSegments = 0;
  supersededOpenSegments = 0;

  constructor(
    readonly identity: string,
    private readonly room: FakeRoom,
  ) {}

  openStream(opts: StreamBytesOptionsLike): FakeByteStreamWriter {
    // Python: a new stream supersedes the open reader (its trailer is not
    // coming); buffered bytes of the superseded segment are dropped.
    if (this.openWriter !== null && !this.openWriter.closed) {
      this.openWriter.discarded = true;
      this.supersededOpenSegments += 1;
    }
    const segment: ReceivedSegment = {
      name: opts.name,
      topic: opts.topic,
      destinationIdentities: [...opts.destinationIdentities],
      attributes: { ...opts.attributes },
      chunks: [],
    };
    const writer = new FakeByteStreamWriter(segment, (closed) => {
      segment.chunks = closed.chunks;
      if (this.openWriter === closed) {
        this.openWriter = null;
      }
      if (!closed.discarded) {
        this.segments.push(segment);
      }
    });
    this.openWriter = writer;
    return writer;
  }

  /** Python `_handle_clear_buffer`: drop buffered audio, return `"ok"`. */
  handleClearBuffer(payload: string): string {
    this.clearCount += 1;
    this.clearPayloads.push(payload);
    if (this.openWriter !== null && !this.openWriter.closed) {
      this.openWriter.discarded = true;
      this.clearedOpenSegments += 1;
      this.openWriter = null;
    }
    return "ok";
  }

  /** Worker -> sender `lk.playback_started` RPC (empty payload). */
  notifyPlaybackStarted(): Promise<string> {
    return this.invokeSenderRpc(RPC_PLAYBACK_STARTED, "");
  }

  /** Worker -> sender `lk.playback_finished` RPC (snake_case JSON payload). */
  notifyPlaybackFinished(
    playbackPosition: number,
    interrupted: boolean,
    synchronizedTranscript: string | null = null,
  ): Promise<string> {
    const payload = JSON.stringify({
      playback_position: playbackPosition,
      interrupted,
      synchronized_transcript: synchronizedTranscript,
    });
    return this.invokeSenderRpc(RPC_PLAYBACK_FINISHED, payload);
  }

  /** Invoke a sender-registered RPC handler as if `identity` sent it. */
  async invokeSenderRpc(
    method: string,
    payload: string,
    callerIdentity: string = this.identity,
  ): Promise<string> {
    const handler = this.room.localParticipant.rpcHandlers.get(method);
    if (!handler) {
      throw new Error(`sender did not register RPC method ${method}`);
    }
    return handler({ callerIdentity, payload });
  }

  get topic(): string {
    return AUDIO_STREAM_TOPIC;
  }
}

export class FakeLocalParticipant {
  readonly identity = "agent-under-test";
  readonly rpcHandlers = new Map<string, RpcHandlerLike>();
  readonly trackPublications = new Map<string, { kind: TrackKind }>();
  readonly rpcResponseTimeouts: (number | undefined)[] = [];

  constructor(private readonly room: FakeRoom) {}

  streamBytes(opts: StreamBytesOptionsLike): Promise<FakeByteStreamWriter> {
    return Promise.resolve(this.room.receiver.openStream(opts));
  }

  performRpc(req: {
    destinationIdentity: string;
    method: string;
    payload: string;
    responseTimeout?: number;
  }): Promise<string> {
    this.rpcResponseTimeouts.push(req.responseTimeout);
    return this.room.routeRpc({
      destinationIdentity: req.destinationIdentity,
      method: req.method,
      payload: req.payload,
    });
  }

  registerRpcMethod(method: string, handler: RpcHandlerLike): void {
    this.rpcHandlers.set(method, handler);
  }

  unregisterRpcMethod(method: string): void {
    this.rpcHandlers.delete(method);
  }
}

export interface RpcCall {
  destinationIdentity: string;
  method: string;
  payload: string;
}

export class FakeRoom extends EventEmitter {
  readonly name = "spike-room";
  readonly isConnected = true;
  readonly localParticipant: FakeLocalParticipant;
  readonly remoteParticipants = new Map<string, FakeRemoteParticipant>();
  readonly receiver: MockAvatarReceiver;
  readonly rpcCalls: RpcCall[] = [];
  /** When true, `lk.clear_buffer` RPCs reject (sender-side failure path). */
  failClearBuffer = false;
  /** Number of upcoming `lingospeak.set_state` RPCs that reject. */
  failSetState = 0;
  /** Number of upcoming `lingospeak.set_state` RPCs answered `"reject"`. */
  rejectSetState = 0;

  constructor(receiverIdentity = "lingospeak-avatar") {
    super();
    this.receiver = new MockAvatarReceiver(receiverIdentity, this);
    this.localParticipant = new FakeLocalParticipant(this);
    this.addRemoteParticipant(receiverIdentity, { video: true });
  }

  addRemoteParticipant(
    identity: string,
    opts: { video?: boolean } = {},
  ): FakeRemoteParticipant {
    const participant = new FakeRemoteParticipant(identity, opts.video ?? false);
    this.remoteParticipants.set(identity, participant);
    return participant;
  }

  /** Route a sender `performRpc` the way the room would deliver it. */
  routeRpc(req: RpcCall): Promise<string> {
    this.rpcCalls.push({ ...req });
    if (req.method === RPC_SET_STATE) {
      if (req.destinationIdentity !== this.receiver.identity) {
        return Promise.reject(
          new Error(`participant ${req.destinationIdentity} not found`),
        );
      }
      if (this.failSetState > 0) {
        this.failSetState -= 1;
        return Promise.reject(new Error("mock set_state RPC failure"));
      }
      if (this.rejectSetState > 0) {
        this.rejectSetState -= 1;
        return Promise.resolve("reject");
      }
      return Promise.resolve("ok");
    }
    if (req.method !== RPC_CLEAR_BUFFER) {
      return Promise.reject(new Error(`unsupported RPC method ${req.method}`));
    }
    if (req.destinationIdentity !== this.receiver.identity) {
      return Promise.reject(
        new Error(`participant ${req.destinationIdentity} not found`),
      );
    }
    if (this.failClearBuffer) {
      return Promise.reject(new Error("mock clear_buffer RPC failure"));
    }
    return Promise.resolve(this.receiver.handleClearBuffer(req.payload));
  }
}

export class FakeRemoteParticipant {
  readonly trackPublications = new Map<string, { kind: TrackKind }>();

  constructor(
    readonly identity: string,
    video: boolean,
  ) {
    if (video) {
      this.trackPublications.set("video-pub", { kind: TrackKind.KIND_VIDEO });
    }
  }
}

/** Let queued microtasks (SDK async start/RPC registration) settle. */
export function nextTick(): Promise<void> {
  const { promise, resolve } = Promise.withResolvers<void>();
  setImmediate(resolve);
  return promise;
}
