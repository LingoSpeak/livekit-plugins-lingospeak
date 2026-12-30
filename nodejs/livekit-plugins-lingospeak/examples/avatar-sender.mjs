// Runnable raw-PCM sender example for the Node avatar plugin.
//
// Connects to a LiveKit room as a sender participant, starts a
// LingospeakAvatarSession against a bare AgentSession container, waits
// for the avatar worker participant to join, sends one short silent PCM
// segment, and disconnects. This path needs no speech-to-text, language
// model, or text-to-speech provider: replace the silent segment with
// your own audio, or use the AgentSession usage in the README for the
// framework audio path.
//
// Prerequisites:
// - the published package installed (`npm install
//   @lingospeak/livekit-plugin-lingospeak` in your project), which is
//   what the import below resolves to;
// - an avatar worker participant running in the room (the Python
//   package's worker, publishing as `lingospeak-avatar` by default);
// - LIVEKIT_URL and LIVEKIT_TOKEN in the environment. Mint the token
//   on your server; this example never reads a LiveKit API secret.
//
// Run from this package directory:
//   LIVEKIT_URL=wss://your-server.example LIVEKIT_TOKEN=... \
//     node examples/avatar-sender.mjs

import { AgentSession, initializeLogger } from "@livekit/agents";
import { Room } from "@livekit/rtc-node";
import { LingospeakAvatarSession } from "@lingospeak/livekit-plugin-lingospeak";

const { LIVEKIT_URL, LIVEKIT_TOKEN } = process.env;
if (!LIVEKIT_URL || !LIVEKIT_TOKEN) {
  console.error(
    "LIVEKIT_URL and LIVEKIT_TOKEN must be set (a room URL and a " +
      "server-minted sender token for that room).",
  );
  process.exit(1);
}

initializeLogger({ pretty: true }); // once, before constructing sessions

const room = new Room();
const avatar = new LingospeakAvatarSession();
avatar.on("playbackStarted", () => console.log("avatar playback started"));
avatar.on("playbackFinished", (event) =>
  console.log(`avatar playback finished (heard ${event.playbackPosition}s)`),
);

// pushPcm() requires a started session, which requires an AgentSession
// container. This example sends raw PCM only, so the container carries
// no providers and `agentSession.start()` is never called.
const agentSession = new AgentSession({});

try {
  await room.connect(LIVEKIT_URL, LIVEKIT_TOKEN);
  await avatar.start(agentSession, room);
  await avatar.waitForJoin();

  // One second of silence at 16 kHz, mono int16. Send your own samples
  // here instead; the rate must stay constant within a segment.
  const silence = new Int16Array(16000);
  await avatar.pushPcm(silence, 16000);
  await avatar.flushSegment();
  console.log("sent one silent segment");
} finally {
  await avatar.aclose().catch(() => {});
  await room.disconnect().catch(() => {});
}
