"""Settings reach every copy (contract 35.2): on ``config:changed`` from another copy, the provider named by the event reads the section again
from its store and applies it as a local save does.  A section that fails keeps its old value, is warned about and raises the health entry
``config:reload`` until a later reload of it works."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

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


class ConfigReloader:
    """The reload runs on the loop the event bus delivers on (the one the stores are used on), so a store's connection is never touched from
    another thread."""

    def __init__(self, options: ConfigReloaderOptions) -> None:
        self._options = options
        self._failing: dict[str, str] = {}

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
        key = f"{provider.id}.{section_id}"
        try:
            await provider.reload_section(section_id)
            if self._failing.pop(key, None) is not None and not self._failing:
                self._options.health.ok()
        except Exception as exc:  # noqa: BLE001 - the section keeps its old value
            message = f"could not reload the setting section {key}: {exc}"
            self._options.warn(message)
            self._failing[key] = message
            self._options.health.failing(message)
