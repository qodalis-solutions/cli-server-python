"""Who reacts to events (contract 26.1): plugins register providers for what their catch-all groups do, the bus lists the rest, the sockets are
counted by pattern.  Asked on every request, nothing is kept.  ``for_source`` gives a plugin its handle, which stamps the plugin's source."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.events import EVENT_SUBSCRIBER_KINDS, CliEventSubscribersProvider, draft_to_dict, is_official_source

logger = logging.getLogger(__name__)

#: A provider that takes longer than this is left out of the answer (contract 26.1).
SUBSCRIBERS_PROVIDER_TIMEOUT_SECONDS = 2.0


@dataclass(eq=False)
class _Registration:
    source: str
    group: Optional[str]
    provider: CliEventSubscribersProvider


class _Registrar:
    def __init__(self, registry: "CliEventSubscribersRegistry", source: str) -> None:
        self._registry = registry
        self._source = source

    def register(self, group: Optional[str], provider: CliEventSubscribersProvider) -> Callable[[], None]:
        registration = _Registration(self._source, group or None, provider)
        self._registry._registrations.append(registration)

        def unregister() -> None:
            if registration in self._registry._registrations:
                self._registry._registrations.remove(registration)

        return unregister

    def count(self, id: str, outcome: str, kind: Optional[str] = None) -> None:  # noqa: A002
        """What one flow or job did with an event (contract 27.1); the kind is the plugin's to say, the official ones are known by their source."""
        # Inferred only for the official flows and jobs plugins: a third-party ``acme-flows`` package is not the flows plugin
        official = re.sub(r"[-_.]+", "-", self._source.lower())
        k = kind or ("flow" if official == "qodalis-cli-server-plugin-flows" else "job" if official == "qodalis-cli-server-plugin-jobs" else None)
        if k:
            self._registry._counter(self._source, k, id, outcome)


_TEXT_FIELDS = ("title", "id", "link", "group", "readPermission", "pauseEffect")


def _entry_problem(entry: dict) -> Optional[str]:
    """Why a provider's entry cannot be listed, else ``None``: the pattern is a non-empty text, the kind one of the known kinds, the optional fields have their
    types and ``count`` is a whole number of 0 or more."""
    if entry.get("kind") not in EVENT_SUBSCRIBER_KINDS:
        return "an unknown kind"
    pattern = entry.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return "no pattern, or a pattern that is not text"
    for name in _TEXT_FIELDS:
        if name in entry and not isinstance(entry[name], str):
            return f"{name} is not text"
    if "system" in entry and not isinstance(entry["system"], bool):
        return "system is not a boolean"
    if "count" in entry and (isinstance(entry["count"], bool) or not isinstance(entry["count"], int) or entry["count"] < 0):
        return "count is not a whole number of 0 or more"
    return None


class CliEventSubscribersRegistry:
    """``bus()`` answers the bus (``subscriptions()``), ``sockets()`` the open events sockets as ``(protocol, patterns)`` rows."""

    def __init__(
        self, bus: Callable[[], Any], sockets: Callable[[], list], timeout_seconds: Callable[[], float] = lambda: SUBSCRIBERS_PROVIDER_TIMEOUT_SECONDS,
        counter: Optional[Callable[[str, str, str, str], None]] = None,
    ) -> None:
        self._bus = bus
        self._sockets = sockets
        #: Counts what a flow or job did with an event (contract 27.1): the bus's ``count_subscriber(source, kind, id, outcome)``.
        self._counter = counter or (lambda source, kind, id, outcome: None)  # noqa: A006
        self.timeout_seconds = timeout_seconds
        #: The providers whose malformed entries were already logged: once per provider, not on every request (the Console polls the route).
        self._logged_malformed: set = set()
        self._registrations: list[_Registration] = []

    def for_source(self, source: str) -> _Registrar:
        return _Registrar(self, source)

    async def collect(self) -> tuple:
        """Every subscriber of this copy, unordered, with the read permission still on it, and whether the answer is incomplete (a provider raised or
        was too slow)."""
        incomplete = False
        entries: list[dict] = []
        replaced: set = set()

        async def one(registration: _Registration) -> None:
            nonlocal incomplete
            # A provider that names a group replaces that group's handler entry, even when it fails
            if registration.group:
                replaced.add(registration.group)
            try:
                drafts = await self._ask(registration)
            except Exception as err:  # noqa: BLE001
                incomplete = True
                name = f"{registration.source}{f' ({registration.group})' if registration.group else ''}"
                logger.warning("events: the subscribers of %s are left out: %s", name, err or type(err).__name__)
                return
            for draft in drafts:
                try:
                    entry = draft_to_dict(draft)
                except (TypeError, ValueError):
                    incomplete = True
                    continue
                problem = _entry_problem(entry)
                if problem:
                    # A malformed entry is left out and the answer says it is incomplete; it never fails the route (contract 32)
                    incomplete = True
                    if registration.source not in self._logged_malformed:
                        self._logged_malformed.add(registration.source)
                        logger.warning("events: an entry of the subscribers of %s is left out: %s", registration.source, problem)
                    continue
                # ``system`` is for the core and the official plugins, as for a subscription
                if entry.get("system") and not is_official_source(registration.source):
                    del entry["system"]
                entries.append({**entry, "source": registration.source})

        await asyncio.gather(*(one(r) for r in list(self._registrations)))
        for sub in self._bus().subscriptions():
            if sub.get("group") and sub["group"] in replaced:
                continue
            entries.append({"kind": "handler", **sub})
        # Sockets: connections per pattern, never who.  A version-1 socket receives everything it may see: pattern `*`
        per_pattern: dict[str, int] = {}
        for protocol, patterns in self._sockets():
            for pattern in dict.fromkeys(["*"] if protocol == 1 else patterns):
                per_pattern[pattern] = per_pattern.get(pattern, 0) + 1
        for pattern, count in per_pattern.items():
            entries.append({"kind": "socket", "pattern": pattern, "source": "core", "count": count})
        return entries, incomplete

    async def _ask(self, registration: _Registration) -> list:
        async def call() -> Any:
            result = registration.provider()
            return await result if inspect.isawaitable(result) else result

        drafts = await asyncio.wait_for(call(), self.timeout_seconds())
        return list(drafts) if isinstance(drafts, (list, tuple)) else []
