export {
  AUDIO_STREAM_NUM_CHANNELS_ATTRIBUTE,
  AUDIO_STREAM_SAMPLE_RATE_ATTRIBUTE,
  AUDIO_STREAM_TOPIC,
  RPC_CLEAR_BUFFER,
  RPC_PLAYBACK_FINISHED,
  RPC_PLAYBACK_STARTED,
  RPC_SET_STATE,
  type AvatarState,
} from "./constants.js";
export {
  DEFAULT_DESTINATION_IDENTITY,
  LingospeakAvatarSession,
  type LingospeakAvatarSessionOptions,
  type PushPcmOptions,
} from "./avatar-session.js";

/** Alias mirroring the Python package (`AvatarSession = LingospeakAvatarSession` in `livekit.plugins.lingospeak`). */
export { LingospeakAvatarSession as AvatarSession } from "./avatar-session.js";
export {
  MAX_PLAYBACK_POSITION_SECONDS,
  MAX_SYNCHRONIZED_TRANSCRIPT_LENGTH,
  parsePlaybackFinishedPayload,
  type PlaybackFinishedPayload,
  type PlaybackRpcTarget,
} from "./playback-rpc.js";
