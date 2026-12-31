"""Qodalis CLI weather plugin — weather information commands, an API and the Console's Weather page."""

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🌤️"

from .weather_api import WEATHER_API_PREFIX, create_weather_router, make_answer_lookup
from .weather_builder import WEATHER_CONSOLE_PAGE, QdWeatherBuilder, QdWeatherPlugin
from .weather_data import (
    PlaceNotFoundError,
    WeatherCache,
    fetch_json,
    fetch_weather_answer,
    map_current_weather,
    map_weather_forecast,
)
from .weather_block_pack import weather_block_pack
from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherModule
from .weather_public import WEATHER_PUBLIC_PREFIX, create_weather_public_router

__all__ = [
    "DEFAULT_WEATHER_LOCATION",
    "WEATHER_API_PREFIX",
    "WEATHER_CONSOLE_PAGE",
    "WEATHER_PUBLIC_PREFIX",
    "QdWeatherBuilder",
    "QdWeatherPlugin",
    "PlaceNotFoundError",
    "WeatherCache",
    "WeatherModule",
    "create_weather_public_router",
    "create_weather_router",
    "make_answer_lookup",
    "weather_block_pack",
    "fetch_json",
    "fetch_weather_answer",
    "map_current_weather",
    "map_weather_forecast",
]
