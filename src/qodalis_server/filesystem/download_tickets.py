"""Short-lived tickets that let ``<img>``, ``<video>``, ``<audio>`` and PDF viewers load
``GET /fs/download?path&inline=1&ticket=`` with a plain URL.

A ticket is 256 random bits, kept only as its SHA-256 in the server's cache (the shared store when several copies run, so any
copy accepts it), valid :data:`DOWNLOAD_TICKET_TTL_SECONDS` for the identity it was issued to and reusable within that time.  On
every use the sign-in provider re-validates the identity (an ended session or a disabled user ends the ticket) and the caller
re-checks the permission.  Never logged."""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any, Awaitable, Callable

#: How long a download ticket lives, in seconds.
DOWNLOAD_TICKET_TTL_SECONDS = 300


class DownloadTickets:
    """Issues and looks up download tickets.  The sign-in provider (the users plugin) attaches two functions: ``identity_of`` turns
    the signed-in caller into a JSON value that names it (``None``: it cannot be re-validated later), and ``resolve`` turns that value
    back into the live identity (``None`` when its session ended or its user is gone)."""

    def __init__(self, cache: Any, now: Callable[[], float] | None = None) -> None:
        # Keys are hashes; the namespace is private so no page shows the identity stored with them
        self._store = cache.namespace("fs-download-tickets", private=True)
        #: Milliseconds.
        self._now = now or (lambda: time.time() * 1000)
        self.identity_of: Callable[[Any], dict | None] | None = None
        self.resolve_identity: Callable[[dict], Awaitable[Any]] | None = None

    @property
    def attached(self) -> bool:
        """True once a sign-in provider attached itself (a protected server)."""
        return self.identity_of is not None and self.resolve_identity is not None

    @staticmethod
    def _key(ticket: str) -> str:
        return hashlib.sha256(ticket.encode("utf-8")).hexdigest()

    async def issue(self, caller: Any) -> dict[str, Any]:
        """Issues a ticket for the caller (without a sign-in provider the ticket is returned and nothing is stored)."""
        ticket = secrets.token_hex(32)
        if caller is not None and self.identity_of is not None:
            identity = self.identity_of(caller)
            # an identity that cannot be re-validated later gets a ticket that never opens (401 invalid_ticket)
            entry = {"expiresAt": self._now() + DOWNLOAD_TICKET_TTL_SECONDS * 1000, "identity": identity}
            from qodalis_server_abstractions.cache import QdCacheOptions

            await self._store.set(self._key(ticket), entry, QdCacheOptions(ttl=DOWNLOAD_TICKET_TTL_SECONDS))
        return {"ticket": ticket, "expiresIn": DOWNLOAD_TICKET_TTL_SECONDS}

    async def resolve(self, ticket: Any) -> Any:
        """The live identity behind a ticket, or ``None`` when it is wrong, expired, or its session or user ended."""
        if not isinstance(ticket, str) or len(ticket) == 0 or len(ticket) > 256:
            return None
        entry = await self._store.get(self._key(ticket))
        if not isinstance(entry, dict) or self._now() > entry.get("expiresAt", 0):
            return None
        identity = entry.get("identity")
        if identity is None or self.resolve_identity is None:
            return None
        try:
            return await self.resolve_identity(identity)
        except Exception:  # noqa: BLE001 - an identity that cannot be resolved ends the ticket
            return None
