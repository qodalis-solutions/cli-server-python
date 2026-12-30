"""Who a turn runs as (spec section 4.3).  A turn outlives the request that started it, so the conversation stores the auth context of the last request
the person made on it (``capture``), and every model call and tool call asks ``current`` for the person as they are now: the permissions of today, or
nothing when the identity ended (the session, the token or the access is gone).

A context is a plain dict: ``userId``, ``userName``, ``permissions``, ``groups?``, ``sessionId?``, ``tokenId?``, ``serverAccess?`` (what the Node server
stores too, so both servers read each other's conversations).  The server's auth provider is anything with ``protect_server`` and, optionally, an async
``revalidate(context)`` that gives the context as it is now, or ``None`` when it ended."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Callable, Optional, Protocol

from .budget import iso

#: How long the stored context of an identity that cannot be revalidated without a request is used after the person's last request.
UNREVALIDATED_MS = 15 * 60_000


class IQdServerAuth(Protocol):
    protect_server: bool

    async def revalidate(self, context: dict[str, Any]) -> Optional[dict[str, Any]]: ...


class OpenCaller(dict):  # type: ignore[type-arg]
    """The caller of a turn on a server that protects nothing: no person is behind it, whatever its permissions say."""


class AiIdentity:
    def __init__(self, *, anonymous: Callable[[], dict[str, Any]], now: Callable[[], datetime], auth: Optional[IQdServerAuth] = None) -> None:
        self._auth = auth
        self._anonymous = anonymous
        self._now = now

    @staticmethod
    def is_open(caller: Any) -> bool:
        """True for the caller of a turn on a server that protects nothing: the tools are called with no caller for it, as the open MCP endpoint does."""
        return isinstance(caller, OpenCaller)

    def capture(self, context: Optional[dict[str, Any]]) -> dict[str, Any]:
        """The identity to store for a request: its context, or the anonymous administrator's on a server without an auth provider."""
        return {"context": copy.deepcopy(dict(context) if context is not None else self._anonymous()), "at": iso(self._now())}

    @staticmethod
    def is_stored(value: Any) -> bool:
        """True when ``value`` (a conversation's ``auth``) is a stored identity."""
        return isinstance(value, dict) and isinstance(value.get("at"), str) and isinstance(value.get("context"), dict)

    async def current(self, stored: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The person as they are now, or ``None`` when the identity ended (the turn then stops with ``identity_ended``).  Nothing here is a request."""
        auth = self._auth
        context = stored["context"]
        # No auth provider, or one that protects nothing (the gate identifies nobody on its routes): open to whoever reaches the server, nothing is
        # checked and no person is behind the turn, so it does not end.  A context with a session or a token is a real person even there: asked again
        if not (auth is not None and auth.protect_server) and context.get("sessionId") is None and context.get("tokenId") is None:
            return OpenCaller(copy.deepcopy(context))
        if auth is None:
            return dict(context)
        # A host adapter's identity (no session, no token) cannot be asked again without its request, and a provider may have no way to ask at all
        can_ask = callable(getattr(auth, "revalidate", None)) and (context.get("sessionId") is not None or context.get("tokenId") is not None)
        if not can_ask:
            age_ms = (self._now() - datetime.fromisoformat(stored["at"].replace("Z", "+00:00"))).total_seconds() * 1000
            return dict(context) if age_ms <= UNREVALIDATED_MS else None
        fresh = await auth.revalidate(context)
        # An account that lost the server access permission is not a person the server serves any more
        if not fresh or fresh.get("serverAccess") is False:
            return None
        return dict(fresh)
