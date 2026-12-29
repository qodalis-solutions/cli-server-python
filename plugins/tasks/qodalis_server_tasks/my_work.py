"""My work (spec section 8): the entries other plugins add through ``tasks.my_work.register(...)`` (the flows plugin: kind ``approval``).

A provider is a duck-typed object (or :class:`MyWorkProvider`) with ``source``, ``kinds`` (a list), ``async list(user, query)`` (``query`` is
``{"kinds", "limit"}``; at most ``limit`` items of the asked kinds, most urgent first) and ``async count(user)`` (the number of items per kind).
An item is a dict ``{kind, id, title, subtitle, url, dueAt, priority, state, source, createdAt}``; ``user`` is anything with ``user_id``,
``user_name``, ``permissions`` and ``can(permission)`` (a :class:`~qodalis_server_tasks.service.TasksCaller`)."""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .store import MY_WORK_KINDS

__all__ = ["MyWorkItem", "MyWorkProvider", "MyWorkRegistry"]

MyWorkItem = dict[str, Any]

_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass
class MyWorkProvider:
    """A provider made of two functions (any object with the same attributes works)."""

    source: str
    kinds: list[str]
    list: Callable[[Any, dict[str, Any]], Awaitable[list[MyWorkItem]]]
    count: Callable[[Any], Awaitable[dict[str, int]]]
    #: Event types that change the provider's counts: the tasks plugin drops its cached My work counts when one is published.
    invalidate_on: list[str] = field(default_factory=list)


async def _within(work: Any, seconds: float, what: str) -> Any:
    try:
        return await asyncio.wait_for(work, seconds)
    except asyncio.TimeoutError:
        raise TimeoutError(f"{what} took more than {int(seconds * 1000)} ms") from None


async def _awaited(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class MyWorkRegistry:
    """The providers of My work.  A provider that fails or is slower than the limit is left out of the answer and named in ``unavailable``."""

    def __init__(self, timeout_ms: float, warn: Optional[Callable[[str], None]] = None, changed: Optional[Callable[[], None]] = None) -> None:
        self.timeout_ms = timeout_ms
        self._warn = warn or (lambda _m: None)
        #: Told when a provider is added or removed.
        self._changed = changed or (lambda: None)
        self._providers: list[Any] = []

    def register(self, provider: Any) -> Callable[[], None]:
        """Registers a provider; returns the function that removes it.  A source or a kind in use, or a kind of the tasks plugin, raises."""
        source = getattr(provider, "source", None)
        if provider is None or not isinstance(source, str) or not _KIND_PATTERN.match(source):
            raise ValueError("a My work provider needs a source (lower-case letters, digits, - and _)")
        kinds = getattr(provider, "kinds", None)
        if not isinstance(kinds, (list, tuple)) or len(kinds) == 0:
            raise ValueError(f"the My work provider {source} needs kinds")
        if not callable(getattr(provider, "list", None)) or not callable(getattr(provider, "count", None)):
            raise ValueError(f"the My work provider {source} needs list and count")
        if any(p.source == source for p in self._providers):
            raise ValueError(f"the My work source {source} is registered")
        for kind in kinds:
            if not isinstance(kind, str) or not _KIND_PATTERN.match(kind):
                raise ValueError(f"{kind} is not a kind of My work")
            if kind in MY_WORK_KINDS or kind in self.kinds():
                raise ValueError(f"the My work kind {kind} is taken")
        self._providers.append(provider)
        self._changed()

        def unregister() -> None:
            if provider in self._providers:
                self._providers.remove(provider)
            self._changed()

        return unregister

    def invalidate_on(self) -> list[str]:
        """The event types the providers named in ``invalidate_on``."""
        return [t for p in self._providers for t in (getattr(p, "invalidate_on", None) or [])]

    def kinds(self) -> list[str]:
        return [k for p in self._providers for k in p.kinds]

    def sources(self) -> list[str]:
        return [p.source for p in self._providers]

    @property
    def _seconds(self) -> float:
        return self.timeout_ms / 1000

    async def counts(self, user: Any) -> dict[str, Any]:
        """The counts of every provider, each bounded in time (the menu badge): a provider that fails or is slow is named in ``unavailable``."""
        totals: dict[str, int] = {}
        unavailable: list[str] = []

        async def one(p: Any) -> None:
            try:
                counts = await _within(_awaited(p.count(user)), self._seconds, f"the My work provider {p.source}")
                for k in p.kinds:
                    totals[k] = _whole(counts.get(k) if isinstance(counts, dict) else None)
            except Exception as err:  # noqa: BLE001
                unavailable.append(p.source)
                self._warn(f"tasks: {err}")

        await asyncio.gather(*(one(p) for p in list(self._providers)))
        return {"totals": totals, "unavailable": sorted(unavailable)}

    async def collect(self, user: Any, kind: Optional[str], limit: int) -> dict[str, Any]:
        """The items and counts of the providers (all, or the one that owns ``kind``), each bounded in time; the others still answer."""
        asked = list(self._providers) if kind is None else [p for p in self._providers if kind in p.kinds]
        items: list[MyWorkItem] = []
        totals: dict[str, int] = {}
        unavailable: list[str] = []

        async def one(p: Any) -> None:
            try:
                kinds = list(p.kinds) if kind is None else [kind]

                async def both() -> Any:
                    return await asyncio.gather(_awaited(p.list(user, {"kinds": kinds, "limit": limit})), _awaited(p.count(user)))

                listed, counts = await _within(both(), self._seconds, f"the My work provider {p.source}")
                mine = set(p.kinds)
                for item in listed:
                    # A provider answers for its own kinds and source only
                    if isinstance(item, dict) and item.get("kind") in mine and item.get("kind") in kinds:
                        items.append({**item, "source": p.source, "priority": item.get("priority") or None, "dueAt": item.get("dueAt") or None})
                for k in p.kinds:
                    totals[k] = _whole(counts.get(k) if isinstance(counts, dict) else None)
            except Exception as err:  # noqa: BLE001
                unavailable.append(p.source)
                self._warn(f"tasks: {err}")

        await asyncio.gather(*(one(p) for p in asked))
        return {"items": items, "totals": totals, "unavailable": sorted(unavailable)}


def _whole(value: Any) -> int:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0
    return max(0, int(n)) if n == n else 0
