"""A sliding-window limit per actor (the tests of ``/connections``)."""

from __future__ import annotations

import time
from typing import Callable, Optional


class ActorRateLimit:
    """A slot is reserved before the work and released when the work turned out not to count; an actor with no slot left has no entry."""

    def __init__(self, max: int, window_ms: float, now: Optional[Callable[[], float]] = None) -> None:  # noqa: A002
        self._max = max
        self._window_ms = window_ms
        self._now = now or (lambda: time.monotonic() * 1000)
        self._calls: dict[str, list[float]] = {}
        self._last = 0.0

    @property
    def size(self) -> int:
        """Actors that hold at least one slot of the window."""
        return len(self._calls)

    def reserve(self, key: str) -> Optional[float]:
        """Takes a slot: its id, or ``None`` when the actor has none left in the window."""
        now = self._now()
        self.sweep()
        recent = [t for t in self._calls.get(key, []) if now - t < self._window_ms]
        if len(recent) >= self._max:
            self._calls[key] = recent
            return None
        # Ids grow, so two slots taken in one millisecond stay apart
        slot = max(now, self._last + 1)
        self._last = slot
        recent.append(slot)
        self._calls[key] = recent
        return slot

    def retry_after_ms(self, key: str) -> float:
        """Milliseconds until the actor has a slot again (0 when it has one now)."""
        now = self._now()
        recent = [t for t in self._calls.get(key, []) if now - t < self._window_ms]
        if len(recent) < self._max:
            return 0
        return max(0, recent[0] + self._window_ms - now)

    def release(self, key: str, slot: float) -> None:
        """Gives a slot back (the call was refused for its input and did not run anything)."""
        left = [t for t in self._calls.get(key, []) if t != slot]
        if left:
            self._calls[key] = left
        else:
            self._calls.pop(key, None)

    def sweep(self) -> None:
        """Drops what left the window and the actors that have nothing left."""
        now = self._now()
        for key in list(self._calls):
            recent = [t for t in self._calls[key] if now - t < self._window_ms]
            if recent:
                self._calls[key] = recent
            else:
                del self._calls[key]
