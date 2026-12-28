"""The requests that are running, by the id the client gave them, so ``POST /cancel`` can stop one."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable


def owner_of(caller: Any) -> str:
    """Who owns a request: the user, else the client address, else everyone anonymous."""
    if caller is None:
        return "anonymous"
    return getattr(caller, "user_id", None) or getattr(caller, "remote_address", None) or "anonymous"


@dataclass
class DataExplorerRunningTicket:
    """A request the executor started: its abort signal and the call that ends it."""

    #: Set when ``cancel`` stops the request or the caller's own signal is set.
    signal: asyncio.Event
    #: Removes the request from the registry.  Call it when the request ends, success or not.
    done: Callable[[], None]
    #: Set when the request was refused (its id is already running for this owner); ``done`` then does nothing.
    error: str | None = None


async def _follow(parent: asyncio.Event, child: asyncio.Event) -> None:
    await parent.wait()
    child.set()


def follow_signal(parent: asyncio.Event | None, child: asyncio.Event) -> Callable[[], None]:
    """Sets ``child`` when ``parent`` is set.  Returns the call that stops following (a task watches ``parent``)."""
    if parent is None:
        return lambda: None
    if parent.is_set():
        child.set()
        return lambda: None
    task = asyncio.get_running_loop().create_task(_follow(parent, child))
    return lambda: task.cancel() if not task.done() else None


class DataExplorerRunningRequests:
    """The requests that are running, by the id the client gave them.  Kept in the process (a request on another copy
    of the server is not seen here).  Only the owner of a request can cancel it."""

    def __init__(self) -> None:
        self._entries: dict[str, Callable[[], None]] = {}
        #: Every running request by the source it reads, with or without an id (a removed source stops them).
        self._by_source: dict[str, set[Callable[[], None]]] = {}

    @staticmethod
    def _key(request_id: str, caller: Any) -> str:
        return f"{owner_of(caller)}\u0000{request_id}"

    def start(self, request_id: str | None, caller: Any, signal: asyncio.Event | None = None, source: str | None = None) -> DataExplorerRunningTicket:
        """Registers a request.  Without an id nothing is registered, but the ticket still has a signal that follows the
        caller's.  An id that the same owner already has running is refused (``error``) and replaces nothing."""
        child = asyncio.Event()
        key = self._key(request_id, caller) if request_id else None
        if key is not None and key in self._entries:
            return DataExplorerRunningTicket(child, lambda: None, f"Request '{request_id}' is already running")
        unfollow = follow_signal(signal, child)
        abort = child.set
        if key is not None:
            self._entries[key] = abort
        if source:
            self._by_source.setdefault(source, set()).add(abort)

        def done() -> None:
            unfollow()
            if key is not None and self._entries.get(key) is abort:
                del self._entries[key]
            if source:
                aborts = self._by_source.get(source)
                if aborts is not None:
                    aborts.discard(abort)
                    if not aborts:
                        del self._by_source[source]

        return DataExplorerRunningTicket(child, done)

    def cancel(self, request_id: str, caller: Any) -> bool:
        """Sets a running request's signal.  ``False`` when no request of this caller has that id (another owner's
        request is not seen)."""
        abort = self._entries.get(self._key(request_id, caller))
        if abort is None:
            return False
        abort()
        return True

    def cancel_source(self, source: str) -> int:
        """Aborts every running request that reads the source (it was changed or removed); returns how many."""
        aborts = list(self._by_source.get(source, ()))
        for abort in aborts:
            abort()
        return len(aborts)
