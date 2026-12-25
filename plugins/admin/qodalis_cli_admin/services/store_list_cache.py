"""The Plugin store's answers (the lists and details the Console's Store tab and the ``admin`` commands read) in the server's cache, under
``admin:marketplace:<kind>:<key>``, tag ``admin:marketplace``, for 300 seconds.  What an install or update decides from is read directly, never from here.
The Console's Refresh sends ``refresh=1``, which forgets the list (or the detail) first, at most once every 10 seconds for each: in between the kept answer
is served (contract 20.3).  Without a cache (a standalone plugin) every call asks the store."""

from __future__ import annotations

import base64
import hashlib
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions.cache import CliCacheOptions, CliRefreshGate

#: Seconds the Plugin store's lists and details are kept.
STORE_LIST_CACHE_SECONDS = 300


class StoreListCache:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.cache: Optional[Any] = None
        self._gate = CliRefreshGate()

    def _key(self, key: str) -> str:
        # Names and queries are caller data: only their hash is in the key
        head, _, rest = key.partition(":")
        digest = base64.urlsafe_b64encode(hashlib.sha256(rest.encode("utf-8")).digest()).decode("ascii").rstrip("=")[:32]
        return f"marketplace:{self.kind}:{head}:{digest}"

    async def read(self, key: str, load: Callable[[], Awaitable[Any]]) -> Any:
        cache = self.cache
        if cache is None:
            return await load()

        async def make() -> dict:
            return {"value": await load()}

        kept = await cache.get_or_create(self._key(key), make, CliCacheOptions(ttl=STORE_LIST_CACHE_SECONDS, tags=["marketplace"]))
        return kept["value"]

    async def refresh(self, entry: str) -> bool:
        """``refresh=1``: forgets every kept list (``search``) or one kept detail (``details:<name>``), unless that entry was refreshed in the last 10
        seconds.  Answers whether it did."""
        if self.cache is None or not self._gate.allow(f"{self.kind}:{entry}"):
            return False
        if entry == "search":
            await self.cache.delete_by_prefix(f"marketplace:{self.kind}:search:")
        else:
            await self.cache.delete(self._key(entry))
        return True
