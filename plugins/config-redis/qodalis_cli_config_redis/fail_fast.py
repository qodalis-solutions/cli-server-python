"""Fail fast (contract 40): after a command was not answered or the connection was refused, the store answers "unavailable" at once for a second instead of making
every call wait for its own timeout.  The same module is in the cache-redis and config-redis plugins (they are published separately)."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Optional, TypeVar

T = TypeVar("T")

#: How long a store answers "unavailable" at once after Redis did not answer.
REDIS_FAIL_FAST_SECONDS = 1.0


def redis_not_reached(err: BaseException) -> bool:
    """A reply of Redis itself (``WRONGTYPE``, ``NOSCRIPT``, a script error) shows Redis is there; a timeout, a refused or lost connection, an abort or an exhausted pool
    is "cannot be reached".  Anything that is not from the client or the network (a bug, a bad value) is neither and never opens the window."""
    try:
        from redis import exceptions as rex
    except ImportError:  # pragma: no cover
        return isinstance(err, (OSError, TimeoutError))
    if isinstance(err, rex.ResponseError):
        return False
    return isinstance(err, (OSError, TimeoutError, rex.ConnectionError, rex.TimeoutError, rex.BusyLoadingError))


class RedisFailFast:
    """The window: ``run`` refuses a call at once while it is open (nothing reaches Redis), and a call that fails because Redis was not reached opens it.
    ``probe`` (a ping) always goes to Redis: an answer closes the window, a failure opens it.  ``seconds`` 0 turns the gate off."""

    def __init__(self, seconds: Optional[float] = None, now: Callable[[], float] = time.monotonic) -> None:
        self.seconds = REDIS_FAIL_FAST_SECONDS if seconds is None else seconds
        self._now = now
        self._until = 0.0
        self.last = ""

    @property
    def is_open(self) -> bool:
        return self._now() < self._until

    def trip(self, err: BaseException) -> None:
        if self.seconds and redis_not_reached(err):
            self.last = str(err) or type(err).__name__
            self._until = self._now() + self.seconds

    def clear(self) -> None:
        self._until = 0.0

    def refusal(self) -> Optional[BaseException]:
        """What a call gets while the window is open; ``None`` when it may go to Redis."""
        if self.is_open:
            return ConnectionError(f"Redis did not answer a moment ago: not asked again for {self.seconds:g} second: {self.last}")
        return None

    async def run(self, call: Callable[[], Awaitable[T]]) -> T:
        refusal = self.refusal()
        if refusal is not None:
            raise refusal
        try:
            return await call()
        except Exception as err:
            self.trip(err)
            raise

    async def probe(self, call: Callable[[], Awaitable[T]]) -> T:
        try:
            result = await call()
        except Exception as err:
            self.trip(err)
            raise
        self.clear()
        return result

    def results(self, results: Any) -> Any:
        """The answers of a pipeline run with ``raise_on_error=False``: an entry that was not answered opens the window."""
        for entry in results or []:
            if isinstance(entry, BaseException):
                self.trip(entry)
        return results
