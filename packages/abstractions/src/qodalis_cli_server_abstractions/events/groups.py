"""Groups are the queues (contract 28.2): the token bucket of ``rate_per_second`` and the list of the groups the server needs."""

from __future__ import annotations

import math
from typing import Any

#: The groups the server needs (contract 28.2).  The three servers flag the same list: ``system`` groups need ``confirm=<group>`` for every action,
#: ``purge: False`` refuses a purge, ``pauseEffect`` is the sentence the Console shows.  The plugins that subscribe them spread their entry into the options.
EVENT_GROUP_DECLARATIONS: dict[str, dict[str, Any]] = {
    "flows.triggers": {"title": "Starts the flows an event triggers", "system": True, "purge": True, "pauseEffect": "No flow is started by an event while this is paused"},
    "flows.waits": {
        "title": "Resumes the flow runs that wait for an event",
        "system": True, "purge": True,
        "pauseEffect": "Waiting runs still reach their timeouts while this is paused, and the events they missed are not delivered again after the timeout",
    },
    "jobs.events": {"title": "Starts the jobs set to run on an event", "system": True, "purge": True, "pauseEffect": "No job set to start on an event is started while this is paused"},
    "jobs.run-requests": {"title": "Starts the jobs that were asked to run now", "system": True, "purge": True, "pauseEffect": "No job that was asked to run now is started while this is paused"},
    "identity.links": {
        "title": "Unlinks the sign-in accounts of a deleted user",
        "system": True, "purge": False, "pauseEffect": "The linked sign-in accounts of a deleted user are not removed while this is paused",
    },
}


def event_group_declaration(group: str) -> dict[str, Any]:
    """The options of ``subscribe`` a system group declares (``title``, ``system``, ``purge``, ``pause_effect``); empty for any other group."""
    d = EVENT_GROUP_DECLARATIONS.get(group)
    return {"title": d["title"], "system": True, "purge": d["purge"], "pause_effect": d["pauseEffect"]} if d else {}


class EventTokenBucket:
    """A token bucket for ``rate_per_second`` (contract 28.2): it holds at most ``max(1, rate)`` tokens and starts full, so a rate under 1/s (which could
    never fill a bucket of a fraction) still lets one delivery start.  Time is passed in (milliseconds), so it is testable and shared as vectors."""

    def __init__(self, rate_per_second: float, now_ms: float) -> None:
        self.rate_per_second = rate_per_second
        self.capacity = max(1.0, float(rate_per_second))
        self.tokens = self.capacity
        self.at = now_ms

    def _refill(self, now_ms: float) -> None:
        # A clock stepped back restarts the bucket from the new time with no tokens, instead of freezing it until the old time is reached again
        if now_ms < self.at:
            self.tokens = 0.0
        elif now_ms > self.at:
            self.tokens = min(self.capacity, self.tokens + ((now_ms - self.at) / 1000) * self.rate_per_second)
        self.at = now_ms

    def available(self, now_ms: float) -> int:
        """Whole tokens available now."""
        self._refill(now_ms)
        return int(math.floor(self.tokens + 1e-9))

    def take(self, wanted: int, now_ms: float) -> int:
        """Takes up to ``wanted`` whole tokens; answers how many were taken."""
        n = min(wanted, self.available(now_ms))
        self.tokens -= n
        return n

    def ms_until_token(self, now_ms: float) -> int:
        """Milliseconds until one whole token is there (0 when there is one)."""
        self._refill(now_ms)
        if self.tokens >= 1 - 1e-9:
            return 0
        return int(math.ceil(((1 - self.tokens) / self.rate_per_second) * 1000))
