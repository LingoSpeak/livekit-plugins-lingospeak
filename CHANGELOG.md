# Changelog

All notable changes to the Python and Node packages are documented in
this file. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - Unreleased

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
  microphone input) and a fuller quickstart.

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
- Speech timing is more reliable. The avatar video now sits two frames
  behind its audio, idle frames are yielded while speech is pending so
  the picture keeps moving, and speech is no longer dropped while the
  queue is busy.
- Idle motion resumes on screen soon after an interrupted reply,
  instead of the picture staying still until the next reply.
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
  was heard from `lastHeardMs` afterwards: it updates once the worker
  confirms playback has finished, so it is not set the moment
  `clear()` returns.
- A listening state sender (`setState`), including automatic wiring
  when the session attaches to an agent session.
- Customer playback. Receive schedule events through the
  `onPlaybackScheduled` option and play the speech audio yourself on
  your own side while the avatar video plays. This mode cannot be
  combined with hosted billing.

#### Changed

- A default setup now reaches the avatar without extra configuration.

#### Fixed

- Invalid playback finished payloads are now rejected instead of being
  passed through.
- Known security advisories in the installation tree are resolved, so
  installations audit clean.
