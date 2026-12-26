"""Fluent builder for the weather plugin: the ``weather`` commands, its API (``/api/v1/qcli/weather``) and the
Console's Weather page (``@qodalis/console-module-weather``, served at ``/qcli/modules/weather``)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter

from qodalis_cli_server_abstractions import register_plugin_health
from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, module_page_of

from .weather_api import WEATHER_API_PREFIX, create_weather_router
from .weather_data import WeatherCache, WeatherFetch, fetch_json
from . import weather_module
from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherLocation, WeatherModule, _resolve

#: The Console's Weather page: its registration (entry and styles are added when served), at
#: ``/qcli/modules/weather`` with a card on the Overview.  No permission: like the commands, a signed-in caller.
WEATHER_CONSOLE_PAGE = {
    "id": "weather",
    "title": "Weather",
    "titles": {
        "es": "Tiempo", "fr": "Météo", "de": "Wetter", "pt": "Tempo", "it": "Meteo",
        "ja": "天気", "ko": "날씨", "zh": "天气", "ru": "Погода", "ro": "Vremea",
    },
    "icon": "🌤️",
    "group": "data",
    "order": 30,
    "widgets": ["overview"],
}


@dataclass
class CliWeatherPlugin:
    """The built weather plugin: mount it with ``CliServerResult.mount_plugin`` (its ``module`` is the commands)."""

    prefix: str
    router: APIRouter
    module: WeatherModule
    cache: WeatherCache
    #: The Console's Weather page, when the package carries its build (mounted with the plugin).
    console_pages: list[Any] = field(default_factory=list)
    #: Open-Meteo in the server's health list (``weather``, contract 37): set by :meth:`on_mount`.
    _health: Any = field(default=None, repr=False)

    def on_mount(self, server: Any) -> None:
        """Hook of ``CliServerResult.mount_plugin``: Open-Meteo is listed in the health list as ``weather``, ``unknown`` until a call was made."""
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None:
            if self._health is not None:
                self._health.unregister()
            self._health = register_plugin_health(services, "weather", "Weather", "Open-Meteo")

    def dispose(self) -> None:
        """The plugin stops: ``weather`` leaves the health list."""
        if self._health is not None:
            self._health.unregister()
            self._health = None

    def set_cache(self, shared: Any) -> None:
        """The server hands over its cache (the namespace ``weather``) when the plugin is mounted: the answers are kept there."""
        self.cache.use_cache(shared)


class CliWeatherBuilder:
    """Fluent builder for the weather plugin."""

    def __init__(self) -> None:
        self._default: WeatherLocation = DEFAULT_WEATHER_LOCATION
        self._fetch: Optional[WeatherFetch] = None
        self._cache: Optional[WeatherCache] = None
        self._console_dir: str | bool | None = None

    def set_default_location(self, location: WeatherLocation) -> CliWeatherBuilder:
        """The place when a command or a request names none: a text, or a function read every time (a setting)."""
        self._default = location
        return self

    def set_fetch(self, fetch: WeatherFetch) -> CliWeatherBuilder:
        """How Open-Meteo's JSON is fetched for a URL (default: over HTTP); the commands and the routes use it."""
        self._fetch = fetch
        return self

    def set_cache(self, cache: WeatherCache) -> CliWeatherBuilder:
        """The routes' cache (default: 10 minutes, 100 places)."""
        self._cache = cache
        return self

    def set_console_dir(self, directory: str | bool) -> CliWeatherBuilder:
        """Where the Console's Weather page is (``@qodalis/console-module-weather``'s build); by default the copy in
        this package (``console/``, ``scripts/copy_console.py``). ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def build(self) -> CliWeatherPlugin:
        default = self._default
        cache = self._cache if self._cache is not None else WeatherCache()
        plugin_ref: list[CliWeatherPlugin] = []

        def watch(resolve: Any) -> Any:
            def watched(url: str) -> Any:
                # Open-Meteo is the outside service: ``ok`` when it answered, ``failing`` when it could not be reached or answered 5xx (a place it does not know is not a failure)
                try:
                    answer = resolve()(url)
                except Exception as exc:  # noqa: BLE001
                    status = re.match(r"HTTP (\d+)", str(exc))
                    health = plugin_ref[0]._health if plugin_ref else None
                    if health is not None:
                        if status and int(status.group(1)) < 500:
                            health.ok()
                        else:
                            health.failing(exc)
                    raise
                health = plugin_ref[0]._health if plugin_ref else None
                if health is not None:
                    health.ok()
                return answer

            return watched

        router = create_weather_router(lambda: _resolve(default), watch(lambda: self._fetch or fetch_json), cache)
        page = module_page_of(
            os.path.dirname(os.path.abspath(__file__)), self._console_dir,
            f"{CONSOLE_MODULES_PREFIX}/weather", WEATHER_CONSOLE_PAGE,
        )
        plugin = CliWeatherPlugin(
            prefix=WEATHER_API_PREFIX, router=router, module=WeatherModule(default, watch(lambda: self._fetch or weather_module._fetch_json)), cache=cache,
            console_pages=[page] if page else [],
        )
        plugin_ref.append(plugin)
        return plugin
