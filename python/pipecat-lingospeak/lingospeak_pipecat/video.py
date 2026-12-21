"""LingoSpeak video service for Pipecat: TTS audio in, avatar video and voice out.

`LingospeakVideoService` is a Pipecat video service, like the Simli, HeyGen
and Tavus services: it sits in the pipeline after the TTS service and
before the output transport. It consumes the bot's voice frames, renders
the avatar locally through the LingoSpeak plugin's video generator, and
pushes synchronized avatar video and voice frames downstream in their
place, so the output transport only ever sends the avatar's media.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from loguru import logger
from livekit import rtc

try:
    from pipecat.frames.frames import (
        EndFrame,
        CancelFrame,
        InterruptionFrame,
        OutputImageRawFrame,
        SpeechOutputAudioRawFrame,
        TTSAudioRawFrame,
        TTSStoppedFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
        Frame,
    )
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessorSetup
    from pipecat.services.ai_service import AIService
    from pipecat.services.settings import ServiceSettings
except ModuleNotFoundError as e:  # pragma: no cover - exercised by import error tests
    raise ImportError(
        "Missing module: pipecat-ai. Install the Pipecat integration with "
        "`pip install pipecat-lingospeak` (which pulls in pipecat-ai), "
        "or add pipecat-ai to your environment explicitly."
    ) from e

from livekit.plugins.lingospeak import LingospeakAvatarConfig, LingospeakVideoGenerator
from livekit.agents.voice.avatar import AudioSegmentEnd

try:
    import numpy as np
except ModuleNotFoundError as e:  # pragma: no cover
    raise ImportError(f"Missing module: numpy ({e})") from e


@dataclass
class LingospeakVideoSettings(ServiceSettings):
    """Settings for the LingoSpeak video service."""

    pass


def _bgra_to_rgb(data: bytes, width: int, height: int) -> bytes:
    """Converts packed BGRA bytes to packed RGB bytes, dropping alpha."""
    pixels = np.frombuffer(data, dtype=np.uint8)
    expected = width * height * 4
    if pixels.size != expected:
        raise ValueError(
            f"BGRA frame has {pixels.size} bytes, expected {expected} "
            f"for a {width}x{height} frame"
        )
    reshaped = pixels.reshape(height, width, 4)
    return np.ascontiguousarray(reshaped[:, :, [2, 1, 0]]).tobytes()


class LingospeakVideoService(AIService):
    """Pipecat video service backed by a local LingoSpeak avatar.

    The avatar speaks the bot's voice: `TTSAudioRawFrame` from a TTS
    service, or `SpeechOutputAudioRawFrame` from a speech-to-speech
    service that streams its voice in real time. The service feeds that
    audio to the avatar generator and pushes the avatar's video and its
    voice, in sync, in place of it. Between turns the generator yields
    idle frames, so the face keeps moving while nothing is spoken.

    Parameters:
        config: The `LingospeakAvatarConfig` for the avatar (package,
            dimensions, frame rate, output audio rate). When neither
            `config` nor `generator` is given, a default config is used
            and the avatar package must come from the environment.
        generator: A pre-built `LingospeakVideoGenerator`, for example
            one created with an already-started engine. Takes precedence
            over `config` when both are given.
        settings: Service settings.
    """

    Settings = LingospeakVideoSettings

    def __init__(
        self,
        *,
        config: LingospeakAvatarConfig | None = None,
        generator: LingospeakVideoGenerator | None = None,
        settings: Settings | None = None,
        **kwargs,
    ):
        default_settings = ServiceSettings(model=None)
        if settings is not None:
            default_settings.apply_update(settings)
        super().__init__(settings=default_settings, **kwargs)

        self._config = config if config is not None else LingospeakAvatarConfig()
        self._generator = generator
        self._pump_task: asyncio.Task | None = None
        # Whether the bot's voice last came as a speech stream
        # (SpeechOutputAudioRawFrame) rather than as TTS audio. The
        # avatar's voice goes downstream as the same kind of audio.
        self._speech_stream = False

    async def setup(self, setup: FrameProcessorSetup):
        """Set up the service: create the generator and start the pump."""
        await super().setup(setup)
        if self._generator is None:
            # Generator creation starts the companion renderer program and
            # can block on its startup handshake, so it runs off the loop.
            self._generator = await asyncio.to_thread(
                LingospeakVideoGenerator, self._config
            )
        self._pump_task = self.create_task(self._pump())

    async def stop(self, frame: EndFrame):
        """Stop the service at pipeline end, then let the end frame pass."""
        await super().stop(frame)
        await self._close()

    async def cancel(self, frame: CancelFrame):
        """Cancel the service, then let the cancel frame pass."""
        await super().cancel(frame)
        await self._close()

    async def cleanup(self):
        """Clean up the service."""
        await super().cleanup()
        await self._close()

    async def _close(self) -> None:
        """Cancels the pump and closes the generator. Idempotent."""
        if self._pump_task is not None:
            await self.cancel_task(self._pump_task)
            self._pump_task = None
        if self._generator is not None:
            generator, self._generator = self._generator, None
            await generator.aclose()

    async def _pump(self) -> None:
        """Pushes generator video and voice frames downstream until closed.

        Runs from setup, so idle frames flow before the bot first speaks.
        Segment-end markers are local to the generator: Pipecat segment
        boundaries already arrived as `TTSStoppedFrame`s on the way in.
        """
        assert self._generator is not None
        try:
            async for item in self._generator:
                if isinstance(item, AudioSegmentEnd):
                    continue
                if isinstance(item, rtc.VideoFrame):
                    try:
                        rgb = _bgra_to_rgb(bytes(item.data), item.width, item.height)
                    except ValueError as e:
                        await self.push_error(
                            error_msg=f"Error converting avatar video frame: {e}",
                            exception=e,
                        )
                        continue
                    await self.push_frame(
                        OutputImageRawFrame(
                            image=rgb,
                            size=(item.width, item.height),
                            format="RGB",
                        )
                    )
                elif isinstance(item, rtc.AudioFrame):
                    frame_type = (
                        SpeechOutputAudioRawFrame
                        if self._speech_stream
                        else TTSAudioRawFrame
                    )
                    await self.push_frame(
                        frame_type(
                            audio=bytes(item.data),
                            sample_rate=item.sample_rate,
                            num_channels=item.num_channels,
                        )
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("LingoSpeak avatar pump failed")
            await self.push_error(
                error_msg=f"LingoSpeak avatar pump failed: {e}", exception=e
            )

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        """Feeds bot voice to the avatar and passes everything else on.

        Audio frames are consumed and never forwarded: the avatar's own
        voice replaces them downstream. `TTSStoppedFrame` flushes the
        current reply segment locally and is swallowed, because the
        avatar's voice follows after it and the output transport must
        not take the stop as the bot having finished speaking. An
        `InterruptionFrame` clears the avatar's reply and is passed on,
        so the output transport drops queued media too.
        """
        await super().process_frame(frame, direction)

        if isinstance(frame, (TTSAudioRawFrame, SpeechOutputAudioRawFrame)):
            if self._generator is None:
                await self.push_error(
                    error_msg="LingoSpeak video service is not set up: "
                    "setup() must run before audio frames are processed"
                )
                return
            self._speech_stream = isinstance(frame, SpeechOutputAudioRawFrame)
            try:
                await self._generator.push_pcm(
                    frame.audio,
                    frame.sample_rate,
                    num_channels=frame.num_channels,
                )
            except Exception as e:
                await self.push_error(
                    error_msg=f"Error sending audio to the avatar: {e}",
                    exception=e,
                )
            return

        if isinstance(frame, TTSStoppedFrame):
            if self._generator is not None:
                try:
                    await self._generator.flush_segment()
                except Exception as e:
                    await self.push_error(
                        error_msg=f"Error flushing the avatar segment: {e}",
                        exception=e,
                    )
            return

        if self._generator is not None:
            if isinstance(frame, InterruptionFrame):
                self._generator.clear()
            elif isinstance(frame, UserStartedSpeakingFrame):
                self._generator.set_state("listening")
            elif isinstance(frame, UserStoppedSpeakingFrame):
                self._generator.set_state("idle")

        await self.push_frame(frame, direction)
