"""Runs the blocking SQLite work off the event loop, in a thread, and stops it with ``Connection.interrupt()`` when the
request is cancelled or times out."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from .sql_engine import Cancelled, Handle

#: Threads that run SQLite work at most at once; more requests wait for a free one.
MAX_WORKERS = 16

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="qd-sqlite")
        return _pool


async def run_in_thread(work: Callable[[Handle], Any], signal: Optional[asyncio.Event] = None) -> Any:
    """Runs ``work(handle)`` in a thread.  When ``signal`` is set, or the awaiting task is cancelled, the work's connection is
    interrupted (SQLite stops the running statement at once) and the call ends with :class:`Cancelled` (or the
    cancellation).  The thread is never left running."""
    if signal is not None and signal.is_set():
        # Cancelled before it started: it never runs.  Left to the wait below, a fast statement that finished in its thread before the watcher was
        # evaluated would land in ``done`` together with the signal, and the cancel would be lost.
        raise Cancelled()
    handle = Handle()
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(_executor(), work, handle)
    watcher = asyncio.ensure_future(signal.wait()) if signal is not None else None
    try:
        if watcher is None:
            return await future
        done, _ = await asyncio.wait({future, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if future in done:
            return future.result()
        # The signal is set: stop the statement and wait for the thread to end
        handle.cancel()
        try:
            await future
        except BaseException:  # noqa: BLE001 - the thread ends with whatever the interrupt made it raise
            pass
        raise Cancelled()
    except asyncio.CancelledError:
        handle.cancel()
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
        if not future.done():
            handle.cancel()
            future.add_done_callback(lambda f: f.cancelled() or f.exception())


def emit_to(handle: Handle, loop: asyncio.AbstractEventLoop, on_rows: Callable[..., Any]) -> Callable[[list[str], list[list[Any]]], None]:
    """A function a worker thread calls to hand a chunk of an export to ``on_rows`` (a coroutine function) on the event
    loop and wait until it is done."""

    def emit(columns: list[str], rows: list[list[Any]]) -> None:
        handle.wait_for(asyncio.run_coroutine_threadsafe(on_rows(columns, rows), loop))

    return emit
