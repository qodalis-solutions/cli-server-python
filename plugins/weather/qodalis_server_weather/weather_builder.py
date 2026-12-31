"""Fluent builder for the weather plugin: the ``weather`` commands, its API (``/api/v1/qd/weather``) and the
Console's Weather page (``@qodalis/console-module-weather``, served at ``/qd/modules/weather``)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter

from qodalis_server_abstractions import register_plugin_health
from qodalis_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, module_page_of

from .weather_api import WEATHER_API_PREFIX, create_weather_router, make_answer_lookup
from .weather_block_pack import WEATHER_PACK_ID, weather_block_pack
from .weather_public import WEATHER_PUBLIC_PREFIX, WeatherPublicAsset, create_weather_public_router
from .weather_data import WeatherCache, WeatherFetch, fetch_json
from . import weather_module
from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherLocation, WeatherModule, _resolve

#: The Console's Weather page: its registration (entry and styles are added when served), at
#: ``/qd/modules/weather`` with a card on the Overview.  No permission: like the commands, a signed-in caller.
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
class QdWeatherPlugin:
    """The built weather plugin: mount it with ``QdServerResult.mount_plugin`` (its ``module`` is the commands)."""

    prefix: str
    router: APIRouter
    module: WeatherModule
    cache: WeatherCache
    #: The Console's Weather page, when the package carries its build (mounted with the plugin).
    console_pages: list[Any] = field(default_factory=list)
    #: The anonymous forecast (``GET /api/qd/weather/public/forecast?city=&units=``), served outside the authenticated API for the block ``weather:forecast``.
    asset_routes: list[Any] = field(default_factory=list)
    #: Open-Meteo in the server's health list (``weather``, contract 37): set by :meth:`on_mount`.
    _health: Any = field(default=None, repr=False)
    #: The site plugin's ``site.blocks`` where this plugin registered its block pack (None without the site plugin, or when the pack was refused).
    _blocks: Any = field(default=None, repr=False)
    #: The host's application (set by :meth:`on_mount`): the route lives in an app of its own, the ``trust_proxy`` setting is the host's.
    _app: Any = field(default=None, repr=False)

    def pack_on(self) -> bool:
        """Whether the pack is registered and not switched off in the site builder (Settings, Plugin blocks): a switched-off pack's public route answers 404."""
        blocks = self._blocks
        if blocks is None:
            return False
        has = getattr(blocks, "has", None)
        return bool(has(WEATHER_PACK_ID)) if callable(has) else True

    def trust_proxy(self) -> Any:
        """The host's ``trust_proxy`` setting (what the address of a visitor is read with); ``False`` before the plugin is mounted."""
        return getattr(getattr(self._app, "state", None), "qd_trust_proxy_hops", False)

    def on_mount(self, server: Any) -> None:
        """Hook of ``QdServerResult.mount_plugin``: Open-Meteo is listed in the health list as ``weather``, ``unknown`` until a call was made."""
        self._app = getattr(server, "app", None)
        # the loader hands this plugin its services bound to its own identity: ``site.blocks`` registers as this plugin and no other
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None:
            if self._health is not None:
                self._health.unregister()
            self._health = register_plugin_health(services, "weather", "Weather", "Open-Meteo")
            # The site plugin is optional: with it (mounted before this plugin) the builder offers the block ``weather:forecast``
            if self._blocks is not None:
                self._blocks.unregister(WEATHER_PACK_ID)
            blocks = services.get("site.blocks") if services.has("site.blocks") else None
            result = blocks.register(weather_block_pack()) if blocks is not None else None
            self._blocks = blocks if result is not None and result.get("ok") else None
        # The public route is open on a server that protects its API (it carries no credentials and answers only while the pack is registered)
        routes = getattr(server, "public_qd_routes", None)
        if isinstance(routes, list) and f"{WEATHER_PUBLIC_PREFIX}/*" not in routes:
            routes.append(f"{WEATHER_PUBLIC_PREFIX}/*")

    def dispose(self) -> None:
        """The plugin stops: ``weather`` leaves the health list."""
        if self._health is not None:
            self._health.unregister()
            self._health = None
        if self._blocks is not None:
            self._blocks.unregister(WEATHER_PACK_ID)
            self._blocks = None

    def set_cache(self, shared: Any) -> None:
        """The server hands over its cache (the namespace ``weather``) when the plugin is mounted: the answers are kept there."""
        self.cache.use_cache(shared)


class QdWeatherBuilder:
    """Fluent builder for the weather plugin."""

    def __init__(self) -> None:
        self._default: WeatherLocation = DEFAULT_WEATHER_LOCATION
        self._fetch: Optional[WeatherFetch] = None
        self._cache: Optional[WeatherCache] = None
        self._console_dir: str | bool | None = None

    def set_default_location(self, location: WeatherLocation) -> QdWeatherBuilder:
        """The place when a command or a request names none: a text, or a function read every time (a setting)."""
        self._default = location
        return self

    def set_fetch(self, fetch: WeatherFetch) -> QdWeatherBuilder:
        """How Open-Meteo's JSON is fetched for a URL (default: over HTTP); the commands and the routes use it."""
        self._fetch = fetch
        return self

    def set_cache(self, cache: WeatherCache) -> QdWeatherBuilder:
        """The routes' cache (default: 10 minutes, 100 places)."""
        self._cache = cache
        return self

    def set_console_dir(self, directory: str | bool) -> QdWeatherBuilder:
        """Where the Console's Weather page is (``@qodalis/console-module-weather``'s build); by default the copy in
        this package (``console/``, ``scripts/copy_console.py``). ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def build(self) -> QdWeatherPlugin:
        default = self._default
        cache = self._cache if self._cache is not None else WeatherCache()
        plugin_ref: list[QdWeatherPlugin] = []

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

        watched_fetch = watch(lambda: self._fetch or fetch_json)
        answer_of = make_answer_lookup(watched_fetch, cache)
        router = create_weather_router(lambda: _resolve(default), watched_fetch, cache, answer_of)
        page = module_page_of(
            os.path.dirname(os.path.abspath(__file__)), self._console_dir,
            f"{CONSOLE_MODULES_PREFIX}/weather", WEATHER_CONSOLE_PAGE,
        )
        plugin = QdWeatherPlugin(
            prefix=WEATHER_API_PREFIX, router=router, module=WeatherModule(default, watch(lambda: self._fetch or weather_module._fetch_json)), cache=cache,
            console_pages=[page] if page else [],
        )
        # the route answers only while the pack is registered and not switched off (the site plugin decides, ``blocks.has``); a page of a site on its own host name may
        # read it, and only that origin; the limit counts the address of the visitor as the server resolves it (``trust_proxy``)
        plugin.asset_routes = [WeatherPublicAsset(create_weather_public_router(
            answer_of, enabled=plugin.pack_on, origin_allowed=lambda origin: _origin_allowed(plugin, origin), trust_proxy=plugin.trust_proxy,
        ))]
        plugin_ref.append(plugin)
        return plugin


async def _origin_allowed(plugin: QdWeatherPlugin, origin: str) -> bool:
    check = getattr(plugin._blocks, "origin_allowed", None) if plugin._blocks is not None else None
    return bool(await check(origin)) if check is not None else False
