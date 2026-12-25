"""Allows a ``refresh=1`` (a read that bypasses and replaces a kept answer) at most once per interval for each entry (contract 20.3): in between the kept answer
is served, so a reader with plain read access cannot drive an external store or a database at request rate."""

from __future__ import annotations

import time
from typing import Callable


class CliRefreshGate:
    def __init__(self, every_ms: float = 10_000, now: Callable[[], float] = lambda: time.time() * 1000, max_entries: int = 1000) -> None:
        self._every, self._now, self._max = every_ms, now, max_entries
        self._last: dict[str, float] = {}

    def allow(self, key: str) -> bool:
        """True (and recorded) when the entry may be refreshed now."""
        now = self._now()
        previous = self._last.get(key)
        if previous is not None and now - previous < self._every:
            return False
        if len(self._last) >= self._max:
            for k in [k for k, at in self._last.items() if now - at >= self._every]:
                del self._last[k]
        if len(self._last) >= self._max:
            return False
        self._last[key] = now
        return True
