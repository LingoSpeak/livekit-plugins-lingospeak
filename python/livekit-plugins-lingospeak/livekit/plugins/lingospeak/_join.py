"""A room join that gives up on a stalled first attempt and joins once more.

A first peer connection that never completes ICE is only given up by the
native SDK after 15 s; its own retry then connects at once. The first
attempt here runs with the SDK join retry off, so that once given up it
can never rejoin under the same identity and replace the second one.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Callable

from livekit import rtc
from livekit.rtc._ffi_client import FfiClient

log = logging.getLogger("livekit.plugins.lingospeak")

# At least three times the healthy p99 connect time (0.36 s measured;
# p99.9 1.8 s).
FIRST_CONNECT_TIMEOUT_S = 2.5

# Set only inside the first attempt's task: the connect request it sends
# gets the single-attempt settings and records that it did.
_first_attempt: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "lingospeak_first_connect", default=None
)
_abandoned: set[asyncio.Task] = set()


def _install() -> None:
    """Wraps the SDK's request call once; `RoomOptions` has no join retry setting."""
    client = FfiClient.instance
    send = client.request
    if getattr(send, "_lingospeak_single_join", False):
        return

    def request(req):
        applied = _first_attempt.get()
        if applied is not None and not applied and req.WhichOneof("message") == "connect":
            options = req.connect.options
            options.join_retries = 0
            # A signal join still in flight when this attempt is given up
            # must not reach the server after the second one.
            options.connect_timeout_ms = int(FIRST_CONNECT_TIMEOUT_S * 1000)
            applied.append(True)
        return send(req)

    setattr(request, "_lingospeak_single_join", True)
    setattr(client, "request", request)


def _disconnect_if_it_joins(task: asyncio.Task, room: rtc.Room) -> None:
    """Lets an abandoned attempt finish, then drops whatever it joined."""
    _abandoned.add(task)

    def _done(done: asyncio.Task) -> None:
        _abandoned.discard(done)
        if done.cancelled() or done.exception() is not None:
            return
        closing = asyncio.create_task(room.disconnect())
        _abandoned.add(closing)
        closing.add_done_callback(_abandoned.discard)

    task.add_done_callback(_done)


async def join_room(
    room: rtc.Room,
    connect: Callable[[rtc.Room], Awaitable[None]],
    replace: Callable[[], rtc.Room],
) -> rtc.Room:
    """Connects `room` with `connect` and returns the room that joined.

    When the first attempt fails or has not joined after
    `FIRST_CONNECT_TIMEOUT_S`, `replace()` supplies a fresh room (with the
    caller's handlers) for one more attempt with the normal settings. If
    the single-attempt settings could not be applied to the first
    request, there is no second attempt.
    """
    _install()
    applied: list[bool] = []
    token = _first_attempt.set(applied)
    try:
        first = asyncio.ensure_future(connect(room))
    finally:
        _first_attempt.reset(token)
    try:
        await asyncio.wait({first}, timeout=FIRST_CONNECT_TIMEOUT_S)
    except asyncio.CancelledError:
        first.cancel()
        raise
    if not applied or (first.done() and first.exception() is None):
        await first
        return room
    log.warning(
        "room join %s; joining once more",
        "failed" if first.done() else f"not done after {FIRST_CONNECT_TIMEOUT_S}s",
    )
    _disconnect_if_it_joins(first, room)
    room = replace()
    await connect(room)
    return room
