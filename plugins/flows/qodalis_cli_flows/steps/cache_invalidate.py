"""``cache.invalidate``: deletes entries of a cache namespace by tag and by key (contract 35.6)."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepError, FlowStepPort

from .step_cache import STEP_CACHE_NAMESPACE

__all__ = ["CACHE_INVALIDATE_MAX", "allowed_cache_namespaces", "create_cache_invalidate_step"]

#: At most this many tags and this many keys in one step.
CACHE_INVALIDATE_MAX = 50


def allowed_cache_namespaces(options: list[str]) -> list[str]:
    """The namespaces a flow may invalidate: ``flows.steps`` and those of the plugin option ``cacheNamespaces``."""
    return [STEP_CACHE_NAMESPACE, *[n for n in options if n != STEP_CACHE_NAMESPACE]]


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str) and v != ""] if isinstance(value, list) else []


def create_cache_invalidate_step(cache: Callable[[], Optional[Any]], namespaces: Callable[[], list[str]]) -> Callable[[FlowStepContext], Awaitable[Any]]:
    """``cache`` answers the server's cache as plugins get it (the plugin service); ``None``: the step is unavailable."""

    async def execute(ctx: FlowStepContext) -> Any:
        namespace = str(ctx.config.get("namespace") if ctx.config.get("namespace") is not None else "")
        allowed = allowed_cache_namespaces(namespaces())
        # Checked again here: the definition may predate a change of the option
        if namespace not in allowed:
            raise FlowStepError("namespace_not_allowed", f"a flow may invalidate only {', '.join(allowed)}, not {namespace}")
        tags, keys = _strings(ctx.config.get("tags")), _strings(ctx.config.get("keys"))
        if len(tags) > CACHE_INVALIDATE_MAX or len(keys) > CACHE_INVALIDATE_MAX:
            raise FlowStepError("config_error", f"at most {CACHE_INVALIDATE_MAX} tags and {CACHE_INVALIDATE_MAX} keys")
        if not tags and not keys:
            raise FlowStepError("config_error", "give tags or keys")
        service = cache()
        if service is None:
            raise FlowStepError("step_unavailable", "the server has no cache service")
        deleted = 0
        try:
            view = service.namespace(namespace)
            for tag in tags:
                deleted += await view.delete_by_tag(tag)
            for key in keys:
                if await view.delete(key):
                    deleted += 1
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("cache_error", str(err)) from None
        return FlowStepPort(port="out", output={"namespace": namespace, "deleted": deleted})

    return execute
