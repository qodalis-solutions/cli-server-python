"""Time and tasks the engine, the worker and the triggers share: ISO times, timers a test can replace, tasks kept referenced."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

__all__ = ["FlowTimer", "REAL_TIMER", "RealTimer", "iso_utc", "parse_iso", "spawn"]

_TASKS: set["asyncio.Task[Any]"] = set()


def spawn(coro: Awaitable[Any], on_error: Optional[Callable[[BaseException], None]] = None) -> "asyncio.Task[Any]":
    """Runs a coroutine as a task that is kept referenced until it ends; its exception goes to ``on_error`` (never lost)."""
    task = asyncio.ensure_future(coro)
    _TASKS.add(task)

    def done(t: "asyncio.Task[Any]") -> None:
        _TASKS.discard(t)
        if not t.cancelled() and t.exception() is not None and on_error is not None:
            on_error(t.exception())  # type: ignore[arg-type]

    task.add_done_callback(done)
    return task


class FlowTimer:
    """Timers the engine and the worker use (tests drive them with a fake clock): ``set(callback, ms)`` answers a handle."""

    def set(self, callback: Callable[[], Any], ms: float) -> Any:
        raise NotImplementedError

    def clear(self, handle: Any) -> None:
        raise NotImplementedError


class RealTimer(FlowTimer):
    def set(self, callback: Callable[[], Any], ms: float) -> Any:
        return asyncio.get_running_loop().call_later(max(ms, 0) / 1000, callback)

    def clear(self, handle: Any) -> None:
        if handle is not None:
            handle.cancel()


REAL_TIMER = RealTimer()


def iso_utc(moment: datetime) -> str:
    """``YYYY-MM-DDTHH:mm:ss.sssZ``."""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_iso(text: str) -> float:
    """Milliseconds since the epoch of an ISO time (``Z`` or an offset)."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000
