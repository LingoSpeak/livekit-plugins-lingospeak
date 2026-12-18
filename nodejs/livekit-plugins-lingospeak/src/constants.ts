/**
 * Frozen wire-contract strings shared with the Python avatar worker.
 *
 * Byte-identical to the Python constants in `livekit-agents` 1.9.2,
 * `livekit/agents/voice/avatar/_datastream_io.py` lines 19-22, which the
 * Python `DataStreamAudioReceiver` registers/handles and the Node
 * `DataStreamAudioOutput` (1.11.0, `dist/voice/avatar/datastream_io.js`)
 * sends on. Renaming any of these is a breaking change to every deployed
 * peer. There is no private
 * transport: audio moves as a byte stream on `lk.audio_stream` with
 * `sample_rate` / `num_channels` string attributes, interruption is the
 * `lk.clear_buffer` RPC, and playout notification is the
 * `lk.playback_started` / `lk.playback_finished` RPCs whose finished
 * payload is snake_case JSON (`playback_position`, `interrupted`,
 * `synchronized_transcript`) per the Python `PlaybackFinishedEvent`
 * dataclass (`livekit/agents/voice/io.py` in 1.9.2). Avatar listening
 * state travels the other way: the bound sender calls
 * `lingospeak.set_state` with the plain state name as payload. In
 * customer playback mode the worker sends the bound sender one
 * `lingospeak.playback_scheduled` RPC per speech frame, carrying the
 * frame's absolute `play_at_ms` epoch time on the lip timeline.
 */
/** Byte-stream topic speech audio frames are sent on. */
export const AUDIO_STREAM_TOPIC = "lk.audio_stream" as const;
/** Stream attribute carrying the segment sample rate, as a decimal string. */
export const AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE = "sample_rate" as const;
/** Stream attribute carrying the interleaved channel count, as a decimal string. */
export const AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE = "num_channels" as const;
/** Interruption RPC: the sender asks the destination worker to drop its buffered audio for the calling sender. */
export const RPC_CLEAR_BUFFER = "lk.clear_buffer" as const;
/** Worker-to-sender RPC reporting that playout of the current segment started. */
export const RPC_PLAYBACK_STARTED = "lk.playback_started" as const;
/** Worker-to-sender RPC reporting that segment playout finished. Its payload is the snake_case JSON `parsePlaybackFinishedPayload` validates. */
export const RPC_PLAYBACK_FINISHED = "lk.playback_finished" as const;
/** Sender-to-worker RPC setting the avatar state. Its payload is the plain `AvatarState` name. */
export const RPC_SET_STATE = "lingospeak.set_state" as const;
/** Worker-to-sender RPC giving one frame's customer-playback schedule. Its payload is what `parsePlaybackScheduledPayload` validates. */
export const RPC_PLAYBACK_SCHEDULED = "lingospeak.playback_scheduled" as const;

/** Avatar listening state sent by `lingospeak.set_state`. */
export type AvatarState = "idle" | "listening" | "thinking";
