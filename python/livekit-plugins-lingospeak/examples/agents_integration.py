"""LiveKit Agents integration: your `AgentSession` streams its reply speech
to the avatar instead of publishing it itself.

Play-once rule: the avatar publishes the synced voice and video. Do not also
publish or play the same speech from the agent session, or it sounds twice.
"""

from __future__ import annotations

from typing import Any


def attach_avatar(agent_session: Any, room: Any, avatar: Any) -> None:
    """Routes the agent session's reply audio output to the avatar.

    Call this before starting the agent session, then start the avatar
    beside it with `await avatar.start(agent_session, room=room)`. The
    avatar binds its audio to the agent that calls `start()`, and audio
    from any other participant is ignored. The room must also be created
    with its own audio output disabled (`RoomOptions(audio_output=False)`):
    setting `output.audio` here is only half of the play-once wiring, and
    without it the agent session publishes the same speech a second time.
    """
    agent_session.output.audio = avatar.create_audio_output(room)
