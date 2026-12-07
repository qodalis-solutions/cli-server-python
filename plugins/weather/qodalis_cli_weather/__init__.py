"""Qodalis CLI weather plugin — weather information commands, an API and the Console's Weather page."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🌤️"

from .weather_api import WEATHER_API_PREFIX, create_weather_router
from .weather_builder import WEATHER_CONSOLE_PAGE, CliWeatherBuilder, CliWeatherPlugin
from .weather_data import (
    PlaceNotFoundError,
    WeatherCache,
    fetch_json,
    fetch_weather_answer,
    map_current_weather,
    map_weather_forecast,
)
from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherModule

__all__ = [
    "DEFAULT_WEATHER_LOCATION",
    "WEATHER_API_PREFIX",
    "WEATHER_CONSOLE_PAGE",
    "CliWeatherBuilder",
    "CliWeatherPlugin",
    "PlaceNotFoundError",
    "WeatherCache",
    "WeatherModule",
    "create_weather_router",
    "fetch_json",
    "fetch_weather_answer",
    "map_current_weather",
    "map_weather_forecast",
]
