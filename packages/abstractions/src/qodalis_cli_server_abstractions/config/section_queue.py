"""Runs the tasks of one key one at a time, in the order they were queued."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")


class CliSectionQueue:
    """Runs the tasks of one key one at a time, in the order they were queued (a failed task does not stop the next).  A config provider
    uses it per section so that a reload and a save never overlap (contract 36)."""

    def __init__(self) -> None:
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def run(self, key: str, task: Callable[[], Awaitable[T]]) -> T:
        lock, waiting = self._locks.get(key) or (asyncio.Lock(), 0)
        self._locks[key] = (lock, waiting + 1)
        try:
            async with lock:
                return await task()
        finally:
            lock, waiting = self._locks[key]
            if waiting <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, waiting - 1)
