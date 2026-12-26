"""A failing service that can be pinged is pinged every few seconds until it answers (contract 40), so a server with no call in between turns ``ok`` by itself."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Optional

#: Seconds between the pings of a failing service.
RECOVERY_PING_SECONDS = 5.0


class RecoveryPing:
    """``start()`` pings every ``seconds`` (one ping at a time) until ``ping`` returns; then ``recovered`` is called and it stops.  A ping that raises is tried again.
    ``stop()`` ends it (when the server stops)."""

    def __init__(self, ping: Callable[[], Awaitable[None]], recovered: Callable[[], None], seconds: Callable[[], float]) -> None:
        self._ping, self._recovered, self._seconds = ping, recovered, seconds
        self._task: Optional["asyncio.Task"] = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._run())
        except RuntimeError:  # no loop: nothing to ping from
            self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._seconds())
            try:
                await self._ping()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                continue
            self._recovered()
            return

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
