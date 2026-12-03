"""Qodalis CLI weather plugin — weather information commands, an API and the Console's Weather page."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🌤️"

from .weather_api import WEATHER_API_PREFIX, create_weather_router
from .weather_builder import WEATHER_CONSOLE_PAGE, CliWeatherBuilder, CliWeatherPlugin
from .weather_data import WeatherCache, fetch_weather_data, map_weather
from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherModule

__all__ = [
    "DEFAULT_WEATHER_LOCATION",
    "WEATHER_API_PREFIX",
    "WEATHER_CONSOLE_PAGE",
    "CliWeatherBuilder",
    "CliWeatherPlugin",
    "WeatherCache",
    "WeatherModule",
    "create_weather_router",
    "fetch_weather_data",
    "map_weather",
]
