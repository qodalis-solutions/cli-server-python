"""Qodalis CLI weather plugin — weather information commands."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🌤️"

from .weather_module import DEFAULT_WEATHER_LOCATION, WeatherModule

__all__ = ["DEFAULT_WEATHER_LOCATION", "WeatherModule"]
