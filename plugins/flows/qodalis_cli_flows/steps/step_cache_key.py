"""The key of the step cache (contract 39): one random key in the private cache namespace ``flows.steps-key``, read once per process, dropped by a
``cache:invalidated`` that covers it."""

from __future__ import annotations

import asyncio
import base64
import binascii
import secrets
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.cache import CliCacheOptions
from qodalis_cli_server_abstractions.cache.cache_invalidation import cache_invalidation_targets

__all__ = ["STEP_KEY_BYTES", "STEP_KEY_ENTRY", "STEP_KEY_NAMESPACE", "StepCacheKey", "invalidation_covers_step_key"]

#: The private cache namespace that holds the key of the step cache.
STEP_KEY_NAMESPACE = "flows.steps-key"
#: The entry of :data:`STEP_KEY_NAMESPACE` that holds the key.
STEP_KEY_ENTRY = "key"
#: The key's size in bytes; the entry holds it as base64.
STEP_KEY_BYTES = 32
#: The cache has no entry without an expiry: ten years stands for none (the entry is lost only by a clear or an eviction).
_STEP_KEY_TTL_SECONDS = 10 * 365 * 86_400
_FULL_KEY = f"{STEP_KEY_NAMESPACE}:{STEP_KEY_ENTRY}"


def invalidation_covers_step_key(data: dict[str, Any]) -> bool:
    """Whether a ``cache:invalidated`` event removes the entry of the key: it names the key, a prefix of it, the namespace as ``all``, or everything."""
    keys, _tags, prefixes = cache_invalidation_targets(data if isinstance(data, dict) else {})
    return _FULL_KEY in keys or any(_FULL_KEY.startswith(prefix) for prefix in prefixes)


def _decode(text: Any) -> Optional[bytes]:
    if not isinstance(text, str):
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) == STEP_KEY_BYTES and base64.b64encode(raw).decode("ascii") == text else None


class StepCacheKey:
    """The key the step cache's entry keys are keyed with (contract 39): 32 random bytes, kept as base64 in the entry ``key`` of the private namespace
    ``flows.steps-key``, made on first use with ``get_or_create`` (so under the cache's lock on a shared store: copies get one key).  It is read once per
    process and kept here; :meth:`invalidated` drops the kept copy when an event says the entry is gone.  The value never leaves this class except as the
    bytes of the HMAC key: nothing logs, lists or sends it.

    ``view`` answers the private namespace ``flows.steps-key`` of the cache, or ``None`` without a cache service."""

    def __init__(self, view: Callable[[], Optional[Any]]) -> None:
        self._view = view
        self._kept: Optional[bytes] = None
        self._loading: Optional["asyncio.Future[bytes]"] = None
        #: Raised by every drop: a read that started before it does not keep its answer.
        self._epoch = 0

    async def get(self) -> Optional[bytes]:
        """The key, or ``None`` without a cache service.  Raises when the cache cannot make or read it."""
        if self._kept is not None:
            return self._kept
        view = self._view()
        if view is None:
            return None
        if self._loading is None:
            epoch = self._epoch

            async def run() -> bytes:
                try:
                    key = await self._load(view)
                    if epoch == self._epoch:
                        self._kept = key
                    return key
                finally:
                    if self._loading is task:
                        self._loading = None

            task = asyncio.ensure_future(run())
            self._loading = task
        return await asyncio.shield(self._loading)

    async def _load(self, view: Any) -> bytes:
        async def factory() -> str:
            return base64.b64encode(secrets.token_bytes(STEP_KEY_BYTES)).decode("ascii")

        async def make() -> Any:
            return await view.get_or_create(STEP_KEY_ENTRY, factory, CliCacheOptions(ttl=_STEP_KEY_TTL_SECONDS))

        found = _decode(await make())
        if found is not None:
            return found
        # What is stored is not a key (written by something else): it is replaced, never used
        await view.delete(STEP_KEY_ENTRY)
        made = _decode(await make())
        if made is None:
            raise RuntimeError("the cache did not keep the key of the step cache")
        return made

    def drop(self) -> None:
        """Drops the kept copy: the next use reads the store again."""
        self._epoch += 1
        self._kept = None

    def invalidated(self, data: dict[str, Any]) -> None:
        """What the handler of ``cache:invalidated`` calls with the event's data: drops the kept copy when the event covers the entry."""
        if invalidation_covers_step_key(data):
            self.drop()
