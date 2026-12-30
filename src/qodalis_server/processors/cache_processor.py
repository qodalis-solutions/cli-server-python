"""``cache``: stats, keys, get and clear (contract section 14).  Reading needs ``cache:read``; ``get`` and ``clear`` need ``cache:manage``."""

from __future__ import annotations

import inspect
import re
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)
from qodalis_server_abstractions.config import has_qd_permission

from ..cache import QdCache
from ..services.cli_command_executor_service import get_qd_caller

READ = "cache:read"
MANAGE = "cache:manage"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _fail(out: CliOutput, message: str) -> int:
    out.error(f"Error: {message}")
    return 1


def _text(command: CliProcessCommand, name: str) -> Optional[str]:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _int_arg(command: CliProcessCommand, name: str, fallback: int, high: int) -> int:
    raw = (command.args or {}).get(name)
    if isinstance(raw, bool):
        return fallback
    n = raw if isinstance(raw, int) else int(raw) if isinstance(raw, str) and raw.isdigit() else None
    return n if n is not None and 1 <= n <= high else fallback


def _printable(value: Any) -> str:
    return _CONTROL.sub(" ", str("" if value is None else value))


def _holds(permission: str) -> bool:
    caller = get_qd_caller()
    return caller is None or has_qd_permission(caller.permissions, permission)


def _percent(hits: int, misses: int) -> str:
    return "" if hits + misses == 0 else f"{round(hits / (hits + misses) * 100)}%"


_STORE = CliCommandParameterDescriptor("store", "The cache to use: main (default), memory (two-level mode) or local", False, "string")


def _store_of(cache: QdCache, command: CliProcessCommand, out: CliOutput) -> Optional[QdCache]:
    """The cache a command names with ``--store``; an error line for another name."""
    store_id = _text(command, "store") or "main"
    found = cache.for_store(store_id)
    if found is None:
        out.error(f"Error: unknown store {_printable(store_id)}: the stores of this server are {', '.join(cache.store_ids())}")
    return found


_NAMESPACE = CliCommandParameterDescriptor("namespace", "Only this namespace (the text of a key before the first `:`)", False, "string")


class CacheStatsProcessor(CliCommandProcessor):
    command = "stats"
    read_only = True
    description = "The cache: backend, size and the counters of each namespace"
    required_permissions = [READ]
    parameters = [_NAMESPACE, _STORE]

    def __init__(self, cache: QdCache) -> None:
        self._cache = cache

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        target = _store_of(self._cache, command, out)
        if target is None:
            return 1
        stats = await target.statistics()
        only = _text(command, "namespace")
        limits = f", limits {stats.max_entries} entries / {stats.max_bytes} bytes" if stats.max_entries else ""
        out.info(f"Backend {stats.backend} ({'shared by the copies' if stats.shared else 'this copy only'}), {stats.entries} entries, {stats.bytes} bytes{limits}, default ttl {stats.default_ttl:g} s")
        rows = [n for n in stats.namespaces if not only or n.name == only]
        registered = self._cache.registered_stats() if not only and not _text(command, "store") else []
        if rows:
            out.table(
                [[n.name, n.entries, n.bytes, n.hits, n.misses, _percent(n.hits, n.misses), n.sets, n.evictions, n.rejected] for n in rows],
                [col.code("Namespace"), col.number("Entries"), col.number("Bytes"), col.number("Hits"), col.number("Misses"), col.text("Hit rate"), col.number("Sets"), col.number("Evictions"), col.number("Rejected")],
            )
        if registered:
            out.info("Kept in this process (registered by plugins, this copy only):")
            out.table(
                [[r["id"], _printable(r["title"]), r["entries"], r["bytes"], _percent(r["hits"], r["misses"]), "yes" if r["canClear"] else ""] for r in registered],
                [col.code("Name"), col.text("What"), col.number("Entries"), col.number("Bytes"), col.text("Hit rate"), col.text("Clearable")],
            )
        return 0


class CacheKeysProcessor(CliCommandProcessor):
    command = "keys"
    read_only = True
    description = "Lists cache keys (sorted, paged)"
    required_permissions = [READ]
    parameters = [
        _NAMESPACE,
        CliCommandParameterDescriptor("q", "Only keys containing this text", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _STORE,
    ]

    def __init__(self, cache: QdCache) -> None:
        self._cache = cache

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        page, size = _int_arg(command, "page", 1, 1_000_000), _int_arg(command, "size", 20, 100)
        target = _store_of(self._cache, command, out)
        if target is None:
            return 1
        items, total = await target.keys(_text(command, "namespace"), _text(command, "q") or "", page, size)
        if not items:
            out.info("No keys." if target.store.lists else f"The {target.store.name} backend cannot list keys.")
            return 0
        out.table([[_printable(k.key), k.bytes, k.expires_at, ", ".join(_printable(t) for t in k.tags)] for k in items],
                  [col.code("Key"), col.number("Bytes"), col.text("Expires"), col.text("Tags")])
        out.info(f"{total} key(s), page {page}")
        return 0


class CacheGetProcessor(CliCommandProcessor):
    command = "get"
    read_only = True
    description = "Shows one cache entry with its value (needs cache:manage)"
    required_permissions = [MANAGE]
    parameters = [CliCommandParameterDescriptor("key", "The key", True, "string"), _STORE]

    def __init__(self, cache: QdCache) -> None:
        self._cache = cache

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        positionals = get_positionals(command)
        key = _text(command, "key") or (positionals[0] if positionals else None)
        if not key:
            return _fail(out, "usage: cache get <key>")
        target = _store_of(self._cache, command, out)
        if target is None:
            return 1
        try:
            entry = await target.entry(key)
        except ValueError as err:
            return _fail(out, str(err))
        if entry is None:
            return _fail(out, f"no cache entry {_printable(key)}")
        tags = f", tags {', '.join(_printable(t) for t in entry['tags'])}" if entry["tags"] else ""
        if target.is_private(entry["key"]):
            out.info(f"{_printable(entry['key'])}: private, {entry['bytes']} bytes, expires {entry['expiresAt']}{tags}; its value is never shown")
            return 0
        out.info(f"{_printable(entry['key'])}: {entry['bytes']} bytes, expires {entry['expiresAt']}{tags}")
        value = entry["value"]
        out.text(_printable(f"{value[:4096]} ..." if len(value) > 4096 else value))
        return 0


class CacheClearProcessor(CliCommandProcessor):
    command = "clear"
    destructive = True
    description = "Deletes cache entries: one key, a tag, a namespace or everything"
    required_permissions = [MANAGE]
    parameters = [
        CliCommandParameterDescriptor("key", "One key", False, "string"),
        CliCommandParameterDescriptor("tag", "Every entry with this tag", False, "string"),
        CliCommandParameterDescriptor("namespace", "Every entry of this namespace", False, "string"),
        CliCommandParameterDescriptor("all", "Everything", False, "boolean"),
        CliCommandParameterDescriptor("registered", "Empty a cache a plugin keeps in its own process (see `cache stats`), on this copy only", False, "string"),
        CliCommandParameterDescriptor("yes", "Confirm", False, "boolean", ["y"]),
        _STORE,
    ]

    def __init__(self, cache: QdCache, audit: Callable[[str], None]) -> None:
        self._cache, self._audit = cache, audit

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        key, tag, namespace = _text(command, "key"), _text(command, "tag"), _text(command, "namespace")
        every = (command.args or {}).get("all") in (True, "true")
        registered = _text(command, "registered")
        if len([v for v in (key, tag, namespace, True if every else None, registered) if v is not None]) != 1:
            return _fail(out, "give exactly one of --key, --tag, --namespace, --all and --registered")
        if (command.args or {}).get("yes") not in (True, "true"):
            return _fail(out, "this deletes cache entries: add --yes to confirm")
        if registered:
            found = self._cache.registered(registered)
            if found is None:
                return _fail(out, f"no registered cache {_printable(registered)}")
            if not callable(found.clear):
                return _fail(out, f"the cache {_printable(registered)} cannot be cleared")
            before = next((s["entries"] for s in self._cache.registered_stats() if s["id"] == registered), 0)
            try:
                result = found.clear()
                if inspect.isawaitable(result):
                    await result
            except Exception as err:  # noqa: BLE001
                return _fail(out, f"clearing {_printable(registered)} failed: {err}")
            cleared = max(0, before - next((s["entries"] for s in self._cache.registered_stats() if s["id"] == registered), 0))
            self._audit(f"registered {registered} (this copy only): {cleared} cleared")
            out.success(f"Cleared {_printable(registered)}: {cleared} entr{'y' if cleared == 1 else 'ies'} on this copy.")
            return 0
        target = _store_of(self._cache, command, out)
        if target is None:
            return 1
        try:
            if key:
                deleted, what = (1 if await target.delete(key) else 0), f"key {key}"
            elif tag:
                deleted, what = await target.delete_by_tag(tag), f"tag {tag}"
            elif namespace:
                deleted, what = await target.clear_namespace(namespace), f"namespace {namespace}"
            else:
                deleted, what = await target.clear_all(), "everything"
        except ValueError as err:
            return _fail(out, str(err))
        if _text(command, "store") not in (None, "main"):
            what = f"store {_text(command, 'store')}, {what}"
        self._audit(f"{what}: {deleted} deleted")
        out.success(f"Deleted {deleted} cache entr{'y' if deleted == 1 else 'ies'} ({_printable(what)}).")
        return 0


class CliCacheCommandProcessor(CliCommandProcessor):
    command = "cache"
    read_only = True  # called alone it prints the counters; the sub-command that clears says destructive
    description = "The server cache: size and counters, keys, one entry, clearing"
    module = "cache"
    icon = "🗄️"

    def __init__(self, cache: QdCache, audit: Callable[[str], None]) -> None:
        self._stats = CacheStatsProcessor(cache)
        self._processors: list[ICliCommandProcessor] = [self._stats, CacheKeysProcessor(cache), CacheGetProcessor(cache), CacheClearProcessor(cache, audit)]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    @property
    def parameters(self) -> list[Any]:
        return self._stats.parameters

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the stats (the root has no permission of its own, so it is checked here)."""
        if not _holds(READ):
            return _fail(out, f"forbidden: missing permission {READ}")
        return await self._stats.handle_output(command, out)
