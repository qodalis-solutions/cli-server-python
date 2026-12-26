"""Settings reach every copy (contract 35.2): on ``config:changed`` from another copy, the provider named by the event reads the section again
from its store and applies it as a local save does.  A section that fails keeps its old value, is warned about and raises the health entry
``config:reload`` until a later reload of it works."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.config import is_reloadable_config_provider

from .cli_config_registry import CliConfigRegistry

logger = logging.getLogger("qodalis_cli.config")

#: The title of the system subscription on ``config:changed`` (core and admin).
CONFIG_RELOAD_TITLE = "Reloads changed settings"
#: The health entry that fails while a section could not be reloaded.
CONFIG_RELOAD_HEALTH_ID = "config:reload"


@dataclass
class ConfigReloaderOptions:
    registry: CliConfigRegistry
    #: This copy's id: an event it published itself is ignored.
    instance_id: str
    #: ``ok()`` and ``failing(message)``.
    health: Any
    warn: Callable[[str], None] = logger.warning
    #: The first wait before a failed reload is tried again, doubling up to ``retry_max_ms`` (default 5 s and 5 min; contract 36).
    retry_base_ms: float = 5_000
    retry_max_ms: float = 300_000
    #: How often the versions of the sections are compared with the store (default 5 min).
    check_interval_ms: float = 300_000
    #: ``call_later(seconds, fn)`` returning a handle with ``cancel()`` (default: the running loop's); a test passes its own clock.
    call_later: Optional[Callable[[float, Callable[[], Any]], Any]] = None


class ConfigReloader:
    """The reload runs on the loop the event bus delivers on (the one the stores are used on), so a store's connection is never touched from
    another thread."""

    def __init__(self, options: ConfigReloaderOptions) -> None:
        self._options = options
        self._failing: dict[str, str] = {}
        self._retries: dict[str, dict[str, Any]] = {}
        self._timer: Any = None
        self._stopped = False
        self._tasks: set[asyncio.Task[Any]] = set()

    def _later(self, seconds: float, fn: Callable[[], Any]) -> Any:
        call_later = self._options.call_later or asyncio.get_running_loop().call_later
        return call_later(seconds, fn)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def join(self) -> None:
        """Waits for the checks and retries running in the background (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def start(self) -> None:
        """Starts the periodic comparison of the sections' versions with the store (every 5 minutes); needs a running loop."""
        if self._timer is not None:
            return
        # A server that starts again after a stop (a restart, a second lifespan) compares again
        self._stopped = False
        self._schedule_check()

    def _schedule_check(self) -> None:
        def tick() -> None:
            if self._stopped:
                return
            self._spawn(self.check())
            self._schedule_check()

        self._timer = self._later(self._options.check_interval_ms / 1000, tick)

    def stop(self) -> None:
        """Ends the comparison and every retry."""
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        for retry in self._retries.values():
            if retry.get("timer") is not None:
                retry["timer"].cancel()
        self._retries.clear()

    async def check(self) -> None:
        """Compares the versions this copy holds with the store's (one query per store, none for a store without ``versions``, which makes
        every section be read again) and reloads the sections whose version differs (a store that counts again from 1 is followed too): a lost ``config:changed`` is repaired (contract 36)."""
        groups: dict[int, tuple[Any, list[tuple[Any, str, int]]]] = {}
        for provider in list(self._options.registry.providers):
            held_versions = getattr(provider, "held_versions", None)
            if not is_reloadable_config_provider(provider) or not callable(held_versions):
                continue
            held = held_versions()
            if not held:
                continue
            _store, items = groups.setdefault(id(held["store"]), (held["store"], []))
            items.extend((provider, s["id"], s["version"]) for s in held["sections"])
        for store, items in groups.values():
            behind = items
            known: Optional[list[int]] = None
            if callable(getattr(store, "versions", None)):
                try:
                    known = await store.versions([(p.id, section) for p, section, _held in items])
                except Exception as exc:  # noqa: BLE001
                    self._options.warn(f"could not compare the setting versions with the store: {exc}")
                    continue
                behind = [item for n, item in enumerate(items) if known[n] != item[2]]
            for item in behind:
                provider, section, held_version = item
                if known is not None:
                    key = f"{provider.id}.{section}"
                    message = f"the setting section {key} is behind the store (this copy holds version {held_version}, the store {known[items.index(item)]})"
                    self._failing[key] = message
                    self._options.health.failing(message)
                await self._reload(provider, section)

    def handler(self, source: str = "core") -> Callable[[Any], Any]:
        """The handler of a subscription.  ``source`` is the plugin that subscribes: ``core`` handles every reloadable provider that names no
        other source, a plugin handles the providers that name it as their ``reload_source``."""
        return lambda event: self.handle(event, source)

    async def handle(self, event: Any, source: str) -> None:
        data = event.data or {}
        if data.get("origin") == self._options.instance_id:
            return
        provider_id = data.get("provider") if isinstance(data.get("provider"), str) else None
        section_id = data.get("section") if isinstance(data.get("section"), str) else None
        if not provider_id or not section_id:
            return
        provider = self._options.registry.find(provider_id)
        if provider is None or not is_reloadable_config_provider(provider) or (getattr(provider, "reload_source", None) or "core") != source:
            return
        await self._reload(provider, section_id)

    async def _reload(self, provider: Any, section_id: str) -> None:
        """Reloads a section; a failure raises the health entry and is tried again after 5 s, 10 s, 20 s ... at most 5 min, until it works."""
        key = f"{provider.id}.{section_id}"
        pending = self._retries.get(key)
        if pending is not None and pending.get("timer") is not None:
            pending["timer"].cancel()
        try:
            await provider.reload_section(section_id)
            self._retries.pop(key, None)
            if self._failing.pop(key, None) is not None and not self._failing:
                self._options.health.ok()
        except Exception as exc:  # noqa: BLE001 - the section keeps its old value
            message = f"could not reload the setting section {key}: {exc}"
            self._options.warn(message)
            self._failing[key] = message
            self._options.health.failing(message)
            if self._stopped:
                return
            attempts = pending["attempts"] if pending is not None else 0
            delay = min(self._options.retry_base_ms * 2 ** attempts, self._options.retry_max_ms)
            retry: dict[str, Any] = {"attempts": attempts + 1}
            retry["timer"] = self._later(delay / 1000, lambda: self._spawn(self._reload(provider, section_id)))
            self._retries[key] = retry
