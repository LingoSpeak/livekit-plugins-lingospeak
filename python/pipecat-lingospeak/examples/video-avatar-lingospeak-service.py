# Copyright (c) 2026 LingoSpeak
#
# SPDX-License-Identifier: MIT
#

"""Pipecat bot with a local LingoSpeak avatar as its face.

The pipeline is the usual Pipecat voice pipeline (transport input, STT,
user aggregator, LLM, TTS), with `LingospeakVideoService` after the TTS
service and before the output transport. The avatar service consumes the
TTS audio, renders the avatar on this machine, and sends synchronized
avatar video and voice to the output transport.

Set `LINGOSPEAK_AVATAR_PACKAGE` to the avatar package to render (a
`.lsavatar` file or folder). The companion renderer program is found the
same way as in the LiveKit plugin: `LINGOSPEAK_HELPER_BIN` or `PATH`.
No credential is needed for the local renderer. Keep provider API keys
in the environment of this server process only.
"""

import os

from dotenv import load_dotenv
from loguru import logger

from pipecat.frames.frames import LLMRunFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from livekit.plugins.lingospeak import LingospeakAvatarConfig
from lingospeak_pipecat import LingospeakVideoService

load_dotenv(override=True)


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    logger.info("Starting bot")

    stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])

    tts = CartesiaTTSService(
        api_key=os.environ["CARTESIA_API_KEY"],
        settings=CartesiaTTSService.Settings(
            voice=os.environ["CARTESIA_VOICE_ID"],
        ),
    )

    avatar_package = os.environ.get("LINGOSPEAK_AVATAR_PACKAGE", "")
    if not avatar_package:
        raise RuntimeError(
            "LINGOSPEAK_AVATAR_PACKAGE is not set: point it at the "
            ".lsavatar package the avatar should render"
        )
    avatar_config = LingospeakAvatarConfig(
        avatar_package=avatar_package,
        width=512,
        height=512,
    )
    lingospeak_ai = LingospeakVideoService(config=avatar_config)

    llm = OpenAILLMService(
        api_key=os.environ["OPENAI_API_KEY"],
        settings=OpenAILLMService.Settings(
            system_instruction="You are a helpful assistant in a voice conversation. Your responses will be spoken aloud, so avoid emojis, bullet points, or other formatting that can't be spoken. Respond to what the user said in a creative, helpful, and brief way.",
        ),
    )

    context = LLMContext()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            lingospeak_ai,
            transport.output(),
            assistant_aggregator,
        ]
    )

    worker = PipelineWorker(
        pipeline,
        idle_timeout_secs=runner_args.pipeline_idle_timeout_secs,
        processor_unusable_policy=ProcessorUnusablePolicy.END,
    )

    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)

    await runner.add_workers(worker)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info("Client connected")
        await worker.queue_frames([LLMRunFrame()])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Client disconnected")
        await runner.cancel()

    await runner.run()


async def bot(runner_args: RunnerArguments):
    """Main bot entry point compatible with Pipecat Cloud."""
    transport = await create_transport(
        runner_args,
        video_out_enabled=True,
        video_out_is_live=True,
        video_out_width=512,
        video_out_height=512,
    )
    await run_bot(transport, runner_args)


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
