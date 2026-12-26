"""What the health entries ``events`` and ``cache`` say about the transport and the store in use (contract 37): the
object's own words (``describe()``), else worded from its ``name``.  Never a connection string."""

from __future__ import annotations

from typing import Any

_TRANSPORTS = {"memory": "memory", "database": "database", "rabbitmq": "RabbitMQ"}
_STORES = {"memory": "memory", "redis": "Redis", "hybrid": "hybrid (memory and Redis)", "distributed": "distributed"}


def _own(obj: Any) -> str | None:
    describe = getattr(obj, "describe", None)
    if callable(describe):
        text = describe()
        if isinstance(text, str) and text:
            return text
    return None


def describe_event_transport(transport: Any) -> str:
    """``memory``, ``database`` (``database (PostgreSQL)`` when the transport says its dialect), ``RabbitMQ``, else its name."""
    name = str(getattr(transport, "name", "") or "")
    return _own(transport) or _TRANSPORTS.get(name, name)


def describe_cache_store(store: Any) -> str:
    """``memory``, ``Redis``, ``hybrid (memory and Redis)``, ``distributed``, else the store's name."""
    name = str(getattr(store, "name", "") or "")
    return _own(store) or _STORES.get(name, name)
