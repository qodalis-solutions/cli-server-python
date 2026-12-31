"""The weather plugin's entry point (``qodalis_server.plugins``): the ``weather`` commands, its API
(``/api/v1/qd/weather``) and the Console's Weather page, with the default place as a setting
(``config set weather.settings.defaultLocation Paris``), read on every command and request.  Installed from the Console
or added in code: ``builder.add_plugin(qodalis_server_weather.plugin, {"defaultLocation": "Paris"})``."""

from __future__ import annotations

from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition, QdConfigValidation

from .weather_builder import QdWeatherBuilder
from .weather_module import DEFAULT_WEATHER_LOCATION

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
#: The site plugin is optional: with it the plugin adds the block ``weather:forecast`` to the builder (``site.blocks``) and serves the public forecast it reads.
#: It declares what it does beyond its server (``QD_PLUGIN_CAPABILITIES``): the block (``site-blocks``) runs a script in the visitors' browsers
#: (``visitor-scripts``) that reads the public forecast (``public-routes``), which it fetches from Open-Meteo (``outbound-http``).
plugin = QdPluginEntryInfo(
    id="weather", package="qodalis-server-plugin-weather", title="Weather", icon="🌤️", optional={"site": "*"},
    capabilities=["site-blocks", "visitor-scripts", "public-routes", "outbound-http"],
)

#: After the site plugin (its order is 60), so ``site.blocks`` exists when the weather block is offered.
order = 80


def settings() -> list[QdConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        QdConfigSettingDefinition(
            key="defaultLocation", label="Default location", description="The place when a command or the Weather page names none",
            type="string", default=DEFAULT_WEATHER_LOCATION, validation=QdConfigValidation(required=True, max=100),
        ),
    ]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Weather", description="The weather commands (Open-Meteo)", settings=settings())
    return QdWeatherBuilder().set_default_location(
        lambda: str(provider.value("settings", "defaultLocation") or DEFAULT_WEATHER_LOCATION),
    ).build()
