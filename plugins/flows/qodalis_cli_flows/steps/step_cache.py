"""The ``cache`` option of ``action.http`` (GET) and ``action.command`` (contract 35.6): a successful result is kept in the cache namespace ``flows.steps``."""

from __future__ import annotations

import hashlib
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepPort
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CliCacheOptions
from qodalis_cli_server_abstractions.expressions import compact_json

__all__ = ["STEP_CACHE_MAX_BYTES", "STEP_CACHE_MAX_TTL_SECONDS", "STEP_CACHE_NAMESPACE", "step_cache_entry_key", "step_cache_tag", "with_step_cache"]

#: The cache namespace of step results.
STEP_CACHE_NAMESPACE = "flows.steps"
#: A result whose JSON is larger than this (256 KB) is never stored.
STEP_CACHE_MAX_BYTES = 256 * 1024
STEP_CACHE_MAX_TTL_SECONDS = 86_400


def step_cache_entry_key(flow_id: str, node_id: str, key: str) -> str:
    """The entry key inside the namespace: ``<flowId>:<nodeId>:<sha256 hex of the evaluated key as UTF-8>``."""
    return f"{flow_id}:{node_id}:{hashlib.sha256(key.encode('utf-8')).hexdigest()}"


def step_cache_tag(flow_id: str) -> str:
    """The tag of every entry of a flow; publishing, disabling or deleting the flow deletes it."""
    return f"flow:{flow_id}"


def with_step_cache(execute: Callable[[FlowStepContext], Awaitable[Any]], cache: Callable[[], Optional[Any]]) -> Callable[[FlowStepContext], Awaitable[Any]]:
    """Wraps the executor of ``action.http`` and ``action.command`` with the ``cache: { key, ttlSeconds }`` option: a hit skips the call and answers the stored
    output with ``cached: true``; a success of at most 256 KB is stored under the key and the flow's tag.  A debug run reads but never stores.  A cache that
    fails never fails the step; without a cache service the step just runs.  ``cache`` answers the view of the namespace ``flows.steps``."""

    async def wrapped(ctx: FlowStepContext) -> Any:
        spec = ctx.config.get("cache")
        view = cache()
        if not isinstance(spec, dict) or view is None:
            return await execute(ctx)
        key = spec.get("key") if isinstance(spec.get("key"), str) else None
        ttl_raw = spec.get("ttlSeconds")
        ttl = min(ttl_raw, STEP_CACHE_MAX_TTL_SECONDS) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) and float(ttl_raw).is_integer() and ttl_raw >= 1 else None
        if key is None or ttl is None:
            return await execute(ctx)
        entry_key = step_cache_entry_key(ctx.flow["id"], ctx.node_id, key)
        try:
            hit = await view.get(entry_key)
            if hit is not CACHE_MISS:
                return FlowStepPort(port="out", output={**hit, "cached": True} if isinstance(hit, dict) else {"value": hit, "cached": True})
        except Exception as err:  # noqa: BLE001
            _warn(ctx, f"flows: reading the step cache failed: {err}")
        result = await execute(ctx)
        if not ctx.debug and isinstance(result, FlowStepPort) and result.port == "out" and result.output is not None and len(compact_json(result.output).encode("utf-8")) <= STEP_CACHE_MAX_BYTES:
            try:
                await view.set(entry_key, result.output, CliCacheOptions(ttl=ttl, tags=[step_cache_tag(ctx.flow["id"])]))
            except Exception as err:  # noqa: BLE001
                _warn(ctx, f"flows: storing a step result in the cache failed: {err}")
        return result

    return wrapped


def _warn(ctx: FlowStepContext, message: str) -> None:
    if ctx.logger is not None:
        ctx.logger.warning("%s", message)
