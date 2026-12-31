# Changelog

All notable changes to the Python and Node packages are documented in
this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The server-started avatar instructions name `maria` as the avatar to use
  and describe the `avatar_coming_soon` refusal (HTTP 409) for avatars that
  are not available yet.
- The published avatar video now defaults to a maintain-resolution
  degradation preference, so bandwidth adaptation lands on framerate and
  quantisation instead of scaling the picture down.
  `LINGOSPEAK_AVATAR_VIDEO_DEGRADATION_PREFERENCE` still overrides it.

### Fixed

- After an interruption, the avatar's closing pictures now present in
  full before the rest picture, and the voice stops at the same point
  the pictures close: sound already queued stops at the cut instead of
  playing out behind the closing pictures, and pictures already drawn
  for that sound present ahead of the closing pictures in order.
  Repeated interrupt signals no longer restart or truncate the close,
  and a stale picture from before the cut is never shown after it.
- The release runbook no longer names the renderer program's repository,
  source layout, or build toolchain.
- The companion renderer instructions name the helper tarballs on
  release v0.3.0 (with SHA256SUMS) verified with plugin 0.3.18,
  instead of a pairing that goes stale with every release.
- When hosted metering stops (for example the billing service refuses
  an interval), the plugin now logs one error per call naming the stop
  reason, the lease and what to check, instead of a warning. The avatar
  session ends with that stop.
- The README version guidance now matches the registries: the two
  Python packages are published together at one version, while the Node
  package's npm version is independent and need not match.
- `AvatarWorker.start` now renews the hosted lease while it is still joining
  the room, so a slow join no longer lets the lease run out. A first room
  join that fails or has not finished after 2.5 seconds is given up, and
  the worker joins once more on a fresh room instead of waiting for the
  native join retry.

### Removed

- Node: the playback-finished message is read in its snake_case form only
  (`playback_position`, `synchronized_transcript`), the form the avatar
  worker sends.

## [0.3.20] - 2026-12-30

### Fixed

- A reply no longer freezes in the middle when the engine falls behind
  and hands out the same rest picture again and again. Those repeats
  were dropped without presenting anything, so the reply never
  finished and pushing more sound blocked. While a reply is still
  speaking they now present paced, like any other picture, and speech
  and presentation keep moving. The rest-picture drop after an
  interruption is unchanged.
- After a second interruption, a rest picture that repeats a closing
  picture already shown is no longer shown again, so the film does
  not jump backwards and the close that follows it still presents in
  full.
- When the engine draws behind realtime for a while, pictures drawn for
  sound that already played more than two frame slots earlier are now
  left out instead of being shown in turn, so the mouth no longer stays
  behind the voice for the rest of the reply after the engine recovers.
  The sound is unchanged.
- At a segment's start, the first sound now waits for the next speaking
  picture for up to 250 ms instead of playing under a repeated picture
  while a cold engine draws its first batch. Mid-segment behaviour is
  unchanged.
- The avatar helper program is now collected when a session ends,
  including when the session ends by cancellation or the engine was
  dropped without being closed, so no helper process is left behind.

### Added

- One log line per answer now records when the first sound and the
  first picture were handed over and the time between them, so a late
  first picture is easy to spot in the logs.

## [0.3.19] - 2026-12-30

### Changed

- The served-by notice is published after the first picture and sound
  instead of during start, so reporting can no longer delay the first
  frame. A helper digest file prepared next to the helper program is
  used when present.

### Fixed

- If the avatar helper program dies during a call, the plugin now
  restarts it inside the same call, bounded by a one-minute window,
  instead of the session ending with it.
- After an interruption, queued closing pictures now present in the
  order they were drawn and never twice in one close, including when
  a second interruption lands while a close is presenting. On slow
  machines the close no longer loses pictures behind rest frames.

## [0.3.16] - 2026-12-28

### Fixed

- On busy machines, the mouth could skip a picture and the sound could
  run ahead for a moment. That is corrected.

## [0.3.15] - 2026-12-26

### Changed

- Between replies only three idle pictures are held ahead by default
  (was eight), so the next reply's first picture starts sooner.
  `idle_frames_ahead` and `LINGOSPEAK_AVATAR_IDLE_FRAMES_AHEAD` still
  override, now from 3 to 25.

### Fixed

- After a stop, a gap picture repeats the picture sent last instead of
  an older kept rest picture; closing pictures of a segment a second
  stop superseded are dropped, and a stopped segment ends before the
  next idle picture is drawn.
- Every picture the engine's film has moved on to is sent, so the film
  no longer stands still while drawn pictures wait behind its step.

## [0.3.14] - 2026-12-25

### Changed

- When a picture is late in the middle of a reply, the reply's sound now
  keeps playing under the last picture instead of pausing for silence. The
  newest picture that has arrived is shown, so the mouth keeps moving while
  pictures are slow and gets back in step once they are on time again. After
  2 seconds without any picture arriving the sound waits as before.

### Added

- After a reply in which a picture was held under the sound, one INFO log
  line reports how many pictures were held and the longest hold in
  milliseconds, for that reply and for the call so far.

### Fixed

- If the avatar helper stops working in the middle of a call, every reply
  still waiting is now finished: one already drawn plays out, and one cut
  short ends as interrupted. Before, these replies could be left without any
  end, so the agent kept waiting for playback to finish.

## [0.3.13] - 2026-12-25

### Changed

- A reply starts sooner: the avatar worker now draws 8 pictures ahead
  instead of 25, so a reply that arrives at rest no longer waits behind
  about a second of idle pictures. Set `idle_frames_ahead` on
  `LingospeakAvatarConfig` or `LINGOSPEAK_AVATAR_IDLE_FRAMES_AHEAD`
  (4 to 25) to change it.

### Added

- The standalone avatar worker now publishes served-by participant
  attributes after joining the room: the package version, the helper
  digest hashed from the resolved helper binary at startup, and the
  serving image digest when the deployment supplies it through the
  environment. An image digest that was not supplied is left unset.
- Added public compatibility checks covering the supported Python
  and Node versions, the Pipecat package, package metadata, and the
  open-source LiveKit server.
- Added the offline quality gate step to the local check.

### Changed

- Prepared the tree for public export with contributor, security,
  conduct, and template files, a runnable Node example, and
  public-facing comment cleanup.

### Fixed

- Hosted speech metering now stops counting while the caller is
  disconnected, with a 5 second grace after a drop and the call
  ending after 60 seconds without a caller.
- Failed interval reports now back off instead of retrying immediately,
  and repeated failures log at most once per minute per call.
- Fixed the missing helper binary message and a stall when closing
  the avatar iterator on Python 3.11.
- Removed internal build details from shipped engine documentation
  and hardened helper frame parsing.
- Corrected the Node lockfile entry for `@jridgewell/trace-mapping`
  so `npm ci` resolves the pinned tree.
- The Pipecat package now builds standalone from its sdist with its
  own in-package version source, and the README notes the tested
  Pipecat version.

## [0.3.0] - 2026-12-21

This release installs beside your current LiveKit agent stack. Both
packages now declare supported version ranges instead of exact pins,
and playback timing and idle motion were tuned so the picture stays
smooth through interruptions and pauses.

### Python (`livekit-plugins-lingospeak`)

#### Added

- A Pipecat video service package was added in the repository. It is
  not published to a registry in this release, so there is nothing new
  to install from it yet.

#### Changed

- Supported ranges replace exact pins. `livekit-agents` 1.9.2 or
  later (below version 2) and `livekit` 1.2.1 or later (below
  version 2) install beside the current releases your own stack
  already uses, instead of forcing the whole stack back to one exact
  version.
- Avatar models now warm up while the room connection is being made,
  instead of on the first reply, so the first frames are ready sooner.
- Playback timing was retuned. The avatar video now sits one frame
  behind its audio, and presented audio is no longer held back.
- Video encoding settings can now be read from environment variables.

#### Fixed

- Interrupted replies now close from the last picture the audience
  actually saw, instead of the last frame produced, so the head no
  longer jumps when an interrupt lands.
- The picture no longer freezes while idle or transition frames are
  being prepared. Held idle slots are filled with paired repeats,
  silence is paired with tail repeats, and the first speech frames
  are paired with audio at the segment head.
- A reply segment now ends cleanly when idle frames keep failing to
  draw, instead of the session waiting on a segment that never
  finishes.
- A playback finished message with invalid contents no longer strands
  the segment it belongs to.

### Node (`@lingospeak/livekit-plugin-lingospeak`)

#### Changed

- `@livekit/agents` and `@livekit/rtc-node` are now peer dependencies
  (`^1.11.0` and `^1.2.4`) instead of bundled copies, so your app and
  the plugin share one copy of each framework. Install them beside
  the plugin, as shown in the README.

## [0.2.0] - 2026-12-17

This release covers everything merged since the last published builds
(Python 0.1.3 and Node 0.1.1). Hosted sessions now
report their usage automatically, speech audio can be pushed in more
ways, and replies interrupt and finish more reliably.

### Python (`livekit-plugins-lingospeak`)

#### Added

- Push raw PCM audio directly with `push_pcm`. Stereo input is
  downmixed automatically, and sample streams can split across calls.
- Playback events that report when speech starts and finishes, and how
  much audio was heard when a reply is interrupted.
- A listening state, so the avatar can show that it is ready for the
  next turn, when the companion renderer program paired with the
  plugin supports it. The listening state is sent automatically when
  the session attaches to an agent session.
- Hosted usage reporting. Hosted sessions report their usage
  automatically, renewal problems stop the session instead of letting
  it run unreported, and a session that ends early keeps its final
  report. Usage reports also carry playback timing for each reply.
- Customer playback. Opt in with `publish_audio=False` to play the
  speech audio yourself on your own side while the avatar video plays,
  following a schedule event that tells you when each piece of audio
  is due. This mode cannot be combined with hosted billing, and that
  combination is refused. The default behavior is unchanged.
- Runnable audio source examples (PCM chunks, WAV files and
  microphone input), a customer playback example, and a fuller
  quickstart.

#### Changed

- Audio now has to come from the bound sender. Audio from any other
  participant no longer drives the avatar.
- With companion renderer program version 0.2.18 or later, an
  interrupted reply fades to rest from the last frame actually shown
  on screen. Earlier companion renderer programs keep the previous
  interrupt behavior.

#### Fixed

- Interrupted replies now stop cleanly instead of leaving queued speech
  behind, and pipelined segments no longer lose their endings. Calling
  `flush_segment` with nothing open, or twice in a row, is now a
  harmless no-op.
- Interrupted replies now fade to rest on screen instead of cutting
  straight from the last speech frame. The fade stays short, so it
  cannot delay whatever comes next.
- The picture no longer freezes after an interrupted reply. Frames
  keep flowing while the next ones are prepared, a very short
  interrupted reply no longer leaves the last frame held on screen,
  and no frames are lost when one reply ends and the next begins.
- A reply interrupted after it had finished speaking still
  completes its fade to rest on screen, instead of cutting
  straight from the last speech frame to the resting picture.
- When a reply is interrupted while its fade to rest is
  already on screen, that fade is kept and finishes on
  screen instead of being cut off.
- When a reply is interrupted, the closing frames continue from
  the last picture shown to the audience. If frames were prepared
  ahead of time, the fade no longer jumps ahead by the prepared
  amount.
- If the companion renderer program stops responding while a
  reply is playing, that reply ends as interrupted instead
  of hanging, and the session can move on.
- Invalid audio input is handled safely. Bad sample rates and overlong
  segments are rejected, and non-finite samples are played as silence
  instead of breaking the session.
- A mismatched sender is now rejected before joining, a bad audio
  stream is dropped instead of taking the session down with it, and
  playback finished messages with invalid contents are rejected.
- The session now stops when the companion renderer program stops,
  instead of continuing silently.
- If the companion renderer program sends a truncated message, or
  claims a message larger than anything a real reply can produce, the
  message is refused and the session follows the usual
  companion-stopped handling, instead of breaking the session or
  setting aside memory for a message that never arrives.
- Speech timing is more reliable. The avatar video now sits two frames
  behind its audio, presented audio is held 20 ms back so the mouth
  lines up with the voice, idle frames are yielded while speech is
  pending so the picture keeps moving, speech is no longer dropped
  while the queue is busy, and the picture no longer cuts to rest in
  the middle of a reply while its audio is still arriving.
- Idle motion resumes on screen soon after an interrupted reply,
  instead of the picture staying still until the next reply.
- Idle frames now continue from the last picture shown on screen
  (with companion renderer program version 0.2.19 or later), instead
  of jumping back to an older picture when speech pauses.
- Messages from the companion renderer program now appear in the
  plugin log instead of being kept silently, so problems are easier
  to spot.
- When the plugin detaches from an agent session, its listening
  state updates stop instead of continuing to fire.
- Turning on debug logging no longer breaks speech forwarding.
- The examples no longer leave a segment open when they fail part way
  through a reply.
- Dependencies used to build and test the package are pinned to exact
  versions, and the shipped documentation now covers only installation
  and usage.

### Node (`@lingospeak/livekit-plugin-lingospeak`)

#### Added

- Push raw PCM audio directly with `pushPcm`, finish a segment with
  `flushSegment`, and interrupt with `clear()`. Read how much audio
  was heard from `lastHeardMs` afterwards: it updates once playback
  finishing is reported back, so it is not set the moment `clear()`
  returns.
- A listening state sender (`setState`), including automatic wiring
  when the session attaches to an agent session.
- Customer playback. Receive schedule events through the
  `onPlaybackScheduled` option and play the speech audio yourself on
  your own side while the avatar video plays. This mode cannot be
  combined with hosted billing.

#### Changed

- A default setup now reaches the avatar without extra configuration.
- A declared dependency that the plugin never loads has been
  removed, so fresh installations no longer fetch it.

#### Fixed

- Invalid playback finished payloads are now rejected instead of being
  passed through.
- When a reply ends interrupted, playback schedule events that
  belong to that interrupted reply and arrive late are now rejected
  instead of reaching your `onPlaybackScheduled` handler, so audio
  from an interrupted reply cannot be played by mistake. Replies
  that finish normally are unaffected.
- Known security advisories in the installation tree are resolved, so
  installations audit clean.
