"""Single-use WebSocket tickets for a shell in ``token`` mode (web-cli#275).

The web terminal never puts a header in a WebSocket URL: it asks
``POST /api/v1/qd/sessions/ws-ticket`` (with the shell token as bearer) and opens the socket with ``?ticket=``.  The
store is in memory and per process, like the users plugin's tickets: tickets are kept by their SHA-256, live
30 seconds and are removed before they are checked, so a second presentation fails.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Callable

#: Lifetime of a ticket in seconds.
TICKET_TTL_SECONDS = 30
#: Outstanding tickets at most (the route answers 503 when full after the sweep of expired ones).
MAX_TICKETS = 10_000


def _digest(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


class ShellTicketStore:
    """Issues and consumes the tickets of the shell socket.  ``clock`` (seconds) and ``max_tickets`` can be replaced
    by tests."""

    def __init__(
        self,
        ttl_seconds: float = TICKET_TTL_SECONDS,
        max_tickets: int = MAX_TICKETS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_tickets = max_tickets
        self.clock = clock
        self._entries: dict[str, float] = {}

    def issue(self) -> str | None:
        """A new ticket (64 hex characters), or ``None`` when the store is still full after sweeping the expired."""
        now = self.clock()
        for key, expires_at in list(self._entries.items()):
            if expires_at <= now:
                self._entries.pop(key, None)
        if len(self._entries) >= self.max_tickets:
            return None
        ticket = secrets.token_hex(32)
        self._entries[_digest(ticket)] = now + self.ttl_seconds
        return ticket

    def consume(self, ticket: str | None) -> bool:
        """Remove the ticket and say whether it was known and not expired."""
        if not ticket:
            return False
        expires_at = self._entries.pop(_digest(ticket), None)
        return expires_at is not None and expires_at > self.clock()


__all__ = ["MAX_TICKETS", "ShellTicketStore", "TICKET_TTL_SECONDS"]
