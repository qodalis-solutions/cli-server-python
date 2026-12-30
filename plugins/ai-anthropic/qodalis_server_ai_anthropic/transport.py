"""The HTTP plumbing of the provider: a wait that a stop interrupts, the lines of a response body, and the code of a failed connection.  The provider's
``signal`` is an ``asyncio.Event``; every wait on the network races it, so a stop (or a shutdown) ends a call that is waiting for the server at once, the way
aborting a ``fetch`` does in the Node server.  Nothing here knows a key: callers scrub what they put in a message."""

from __future__ import annotations

import asyncio
import codecs
import errno
from typing import Any, AsyncIterator, Awaitable, Optional, TypeVar

import httpx

T = TypeVar("T")

#: The timeouts of Node's global ``fetch`` (undici's default agent): 10 s to connect, 300 s for the response headers and between two chunks of the body; none
#: for a write or for waiting on the pool.  A silent or black-holed host ends as a network error instead of hanging the caller.
CLIENT_TIMEOUT = httpx.Timeout(connect=10, read=300, write=None, pool=None)


class Aborted(Exception):
    """The signal was set while waiting."""


async def or_abort(awaitable: Awaitable[T], signal: asyncio.Event) -> T:
    """The result of ``awaitable``, or ``Aborted`` when ``signal`` is set first (the waiting call is cancelled and awaited)."""
    task = asyncio.ensure_future(awaitable)
    stop = asyncio.ensure_future(signal.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        task.cancel()
        stop.cancel()
        await asyncio.gather(task, stop, return_exceptions=True)
        raise
    if signal.is_set():
        finished = task.done() and not task.cancelled() and task.exception() is None
        task.cancel()
        stop.cancel()
        await asyncio.gather(task, stop, return_exceptions=True)
        if finished:
            # the call finished at the moment of the stop: its result (an open streamed response) would never be closed
            await close(task.result())
        raise Aborted()
    stop.cancel()
    await asyncio.gather(stop, return_exceptions=True)
    return task.result()


async def read_lines(response: httpx.Response, signal: asyncio.Event) -> AsyncIterator[str]:
    """The lines of a response body as received: split on line feeds (a carriage return before one is dropped), a multi-byte character cut between chunks is
    kept whole.  A stop ends the iteration.  The body is read as it arrives, never buffered whole."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    chunks = response.aiter_bytes().__aiter__()

    async def next_chunk() -> Optional[bytes]:
        try:
            return await chunks.__anext__()
        except StopAsyncIteration:
            return None

    buffer = ""
    while True:
        try:
            chunk = await or_abort(next_chunk(), signal)
        except Aborted:
            return
        if chunk is None:
            break
        buffer += decoder.decode(chunk)
        while True:
            at = buffer.find("\n")
            if at < 0:
                break
            line, buffer = buffer[:at], buffer[at + 1:]
            yield line[:-1] if line.endswith("\r") else line
    buffer += decoder.decode(b"", final=True)
    if buffer:
        yield buffer[:-1] if buffer.endswith("\r") else buffer


def failure_code(error: BaseException) -> Optional[str]:
    """The system's name for why a connection failed (``ECONNREFUSED``, ``ENOTFOUND``...), else the name of the failure's class; never the failure's text,
    which may carry the address or a credential."""
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ == "gaierror":
            return "ENOTFOUND"
        if isinstance(current, OSError) and current.errno and current.errno in errno.errorcode:
            return errno.errorcode[current.errno]
        current = current.__cause__ or current.__context__
    return type(error).__name__


async def close(response: Any) -> None:
    """Closes a response (and its connection), whatever state it is in."""
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001 - closing is best effort
        pass
