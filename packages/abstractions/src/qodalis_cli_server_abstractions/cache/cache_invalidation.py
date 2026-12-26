"""The data of ``cache:invalidated`` (contract 35.3): what a copy announces it deleted and what a copy that receives the event removes.  One reading of the event
is shared by the cache service (stores that are not shared) and the Redis hybrid store, so both say the same thing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from .cli_cache import cache_namespace_of

#: At most this many keys in one ``cache:invalidated`` event; more keys of a namespace become ``all`` for that namespace (contract 35.3).
CACHE_INVALIDATION_MAX_KEYS = 100

_NAMESPACE_PREFIX = re.compile(r"^[^:]+:\Z")


@dataclass
class CacheChange:
    """What was deleted: full names (``<namespace>:<name>``).  ``pending`` is the Redis hybrid's mark of a delete Redis refused (contract 25)."""

    keys: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)
    pending: bool = False


def cache_invalidation_events(origin: str, change: Optional[CacheChange] = None, **kwargs: Any) -> list[dict[str, Any]]:
    """The events that announce a change: one per namespace the change touches.  More than :data:`CACHE_INVALIDATION_MAX_KEYS` keys of a namespace become
    ``{namespace, all: True}``; the prefix ``<namespace>:`` is the same as ``all``; the empty prefix is ``{all: True}``.  The keys of the ``default`` namespace
    (no ``:``) have no prefix that clears them, so they go in events of at most 100."""
    change = change or CacheChange(**kwargs)
    base: dict[str, Any] = {"pending": True} if change.pending else {}
    out: list[dict[str, Any]] = []
    keys_of: dict[str, list[str]] = {}
    for key in change.keys:
        keys_of.setdefault(cache_namespace_of(key), []).append(key)
    for namespace, keys in keys_of.items():
        if namespace == "default":
            for i in range(0, len(keys), CACHE_INVALIDATION_MAX_KEYS):
                out.append({"origin": origin, "namespace": namespace, "keys": keys[i:i + CACHE_INVALIDATION_MAX_KEYS], **base})
        elif len(keys) > CACHE_INVALIDATION_MAX_KEYS:
            out.append({"origin": origin, "namespace": namespace, "all": True, **base})
        else:
            out.append({"origin": origin, "namespace": namespace, "keys": keys, **base})
    for tag in change.tags:
        out.append({"origin": origin, "namespace": cache_namespace_of(tag), "tags": [tag], **base})
    for prefix in change.prefixes:
        if prefix == "":
            out.append({"origin": origin, "all": True, **base})
        elif _NAMESPACE_PREFIX.match(prefix):
            out.append({"origin": origin, "namespace": prefix[:-1], "all": True, **base})
        else:
            out.append({"origin": origin, **({"namespace": cache_namespace_of(prefix)} if ":" in prefix else {}), "prefixes": [prefix], **base})
    return out


def cache_invalidation_targets(data: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """What a copy that receives the event removes: ``(keys, tags, prefixes)`` (``all`` is a prefix: the namespace's, or the empty one)."""

    def names(value: Any) -> list[str]:
        return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []

    prefixes = names(data.get("prefixes"))
    if data.get("all") is True:
        namespace = data.get("namespace")
        prefixes.append(f"{namespace}:" if isinstance(namespace, str) and namespace else "")
    return names(data.get("keys")), names(data.get("tags")), prefixes
