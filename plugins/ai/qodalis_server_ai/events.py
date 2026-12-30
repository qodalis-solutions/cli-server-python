"""The events of the assistant: the stream of a conversation as server-sent events (spec 4.6), and the event the Console's socket carries
(``ai:conversation-updated``).  The stream reads the stored events of the conversation from the number the client names, so a client that left and came
back (``after=<seq>``) gets what it missed, once; it wakes at once for an event this copy wrote and polls the store for the ones another copy wrote.

Known minors, as in Node: a slow client is not waited for (a batch of 200 events is written without a check of what the client has read, the transport
buffers it), and an event another copy wrote reaches the client after the next poll (1 s)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Optional

from fastapi.responses import StreamingResponse

from qodalis_server_abstractions.events import QdEventDeclaration

from .store import AiStore

#: The event to the Console's socket: the history list and another open tab refresh.
AI_CONVERSATION_UPDATED = "ai:conversation-updated"

#: The events the plugin sends to clients.
AI_CLIENT_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(AI_CONVERSATION_UPDATED, "A conversation of the assistant was created, renamed, deleted or changed state; sent to its owner only", "AI assistant",
                       audience="authenticated", sample={"conversationId": "c1"}, schema={"type": "object", "properties": {"conversationId": {"type": "string"}}}),
]

#: After this many milliseconds of silence a comment line keeps the connection open (spec: 20 seconds).
SSE_COMMENT_MS = 20_000
#: How often the stored events are read again for the ones another copy of the server wrote.
SSE_POLL_MS = 1000
#: Events read at once.
BATCH = 200


class AiEventHub:
    """Wakes the streams of a conversation when an event of this copy was written."""

    def __init__(self) -> None:
        self._waiters: dict[str, set[asyncio.Event]] = {}

    def wake(self, conversation_id: str) -> None:
        for waiter in list(self._waiters.get(conversation_id, ())):
            waiter.set()

    def wake_all(self) -> None:
        for conversation_id in list(self._waiters):
            self.wake(conversation_id)

    async def wait(self, conversation_id: str, ms: float, signal: asyncio.Event) -> None:
        """Returns after ``ms``, at a wake-up of the conversation or when the signal is set, whichever is first."""
        woken = asyncio.Event()
        group = self._waiters.setdefault(conversation_id, set())
        group.add(woken)
        tasks = [asyncio.ensure_future(woken.wait()), asyncio.ensure_future(signal.wait())]
        try:
            await asyncio.wait(tasks, timeout=ms / 1000, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            group.discard(woken)
            if not group and self._waiters.get(conversation_id) is group:
                del self._waiters[conversation_id]


def sse_block(event: dict[str, Any]) -> str:
    """One event as a server-sent events block: ``event:`` the type, ``id:`` the seq, ``data:`` JSON."""
    type_ = str(event["type"]).replace("\r", "").replace("\n", "")
    return f"event: {type_}\nid: {event['seq']}\ndata: {json.dumps(event.get('data'), separators=(',', ':'), ensure_ascii=False)}\n\n"


class AiStreams:
    """The streams that are open, so that a shutdown can end them."""

    def __init__(self, store: AiStore, hub: AiEventHub, comment_ms: Optional[int] = None, poll_ms: Optional[int] = None, logger: Any = None) -> None:
        self.logger = logger
        self.store = store
        self.hub = hub
        self.comment_ms = comment_ms if comment_ms is not None else SSE_COMMENT_MS
        self.poll_ms = poll_ms if poll_ms is not None else SSE_POLL_MS
        self._open: set[asyncio.Event] = set()
        #: Set by ``close_all``: a stream that wakes reads what is stored one last time, then ends.
        self.closing = False

    @property
    def open_count(self) -> int:
        return len(self._open)

    def serve(self, conversation_id: str, after: int) -> StreamingResponse:
        """The events of a conversation from ``after`` (exclusive) until the client leaves or the plugin shuts down."""
        return StreamingResponse(self._events(conversation_id, after), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"})

    async def _events(self, conversation_id: str, after: int) -> AsyncIterator[str]:
        leave = asyncio.Event()
        self._open.add(leave)
        cursor = after
        last_write = time.monotonic()
        try:
            while not leave.is_set():
                events = await self.store.events.after(conversation_id, cursor, BATCH)
                for event in events:
                    if leave.is_set():
                        break
                    yield sse_block(event)
                    cursor = event["seq"]
                    last_write = time.monotonic()
                if self.closing:
                    # The plugin shuts down: what was written until now (the ``restarting`` event of the turns) went out above
                    if len(events) < BATCH:
                        break
                    continue
                if len(events) == BATCH:
                    continue
                if (time.monotonic() - last_write) * 1000 >= self.comment_ms:
                    yield ": keep-alive\n\n"
                    last_write = time.monotonic()
                await self.hub.wait(conversation_id, max(1.0, min(self.poll_ms, self.comment_ms - (time.monotonic() - last_write) * 1000)), leave)
        except Exception as error:  # noqa: BLE001 - the store failed: the stream ends, the client reconnects with the last id it saw
            if self.logger is not None:
                try:
                    self.logger.error(f"ai: the event stream of conversation {conversation_id} ended, the store failed: {type(error).__name__}: {error}")
                except Exception:  # noqa: BLE001
                    pass
            return
        finally:
            # A client that went away cancels the generator at its next wait: nothing is left behind
            self._open.discard(leave)

    def close_all(self) -> None:
        """Ends every open stream after one last read of what is stored (the clients reconnect to another copy or to this one when it is back)."""
        self.closing = True
        self.hub.wake_all()
