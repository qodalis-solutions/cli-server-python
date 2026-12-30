"""Weather CLI module providing current conditions and forecast commands."""

from __future__ import annotations

import asyncio

from typing import Any, Callable, Optional, Union

from qodalis_server import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
    get_positional_text,
)
from qodalis_server_abstractions import CliCommandExample, CliOutput, col

from .weather_data import WeatherFetch, fetch_json, fetch_weather_answer, map_current_weather, map_weather_forecast


#: The place when a command names none (``WeatherModule(default_location=...)``, the plugin's setting).
DEFAULT_WEATHER_LOCATION = "London"

#: A place, or a function giving it on every command (a setting read live).
WeatherLocation = Union[str, Callable[[], str]]


def _resolve(default: WeatherLocation) -> str:
    value = default() if callable(default) else default
    return str(value).strip() if value is not None and str(value).strip() else DEFAULT_WEATHER_LOCATION


def _get_location(command: CliProcessCommand, default: WeatherLocation = DEFAULT_WEATHER_LOCATION) -> str:
    """Extract the location from command args or value, else the default place."""
    if "location" in command.args:
        return str(command.args["location"])
    location = get_positional_text(command)
    if location:
        return location
    return _resolve(default)


#: The commands' fetch unless the module was given one (tests replace it).
_fetch_json = fetch_json


def _lookup(fetch: Optional[WeatherFetch], location: str) -> Any:
    return fetch_weather_answer(location, fetch or _fetch_json)


async def _write_current(out: CliOutput, location: str, fetch: Optional[WeatherFetch] = None) -> int:
    """Output v2: a progress, a heading ``Weather for <area>, <country>`` and a typed key-value of the conditions."""
    progress = out.progress(f"Fetching the weather for {location}")
    try:
        current = map_current_weather(await asyncio.to_thread(_lookup, fetch, location), location)
        heading = f"Weather for {current['location']}"
        entries = [
            {"key": "Condition", "value": current["condition"]},
            {"key": "Temperature (\u00b0C)", "value": current["temperatureC"], "type": "number"},
            {"key": "Feels like (\u00b0C)", "value": current["feelsLikeC"], "type": "number"},
            {"key": "Humidity (%)", "value": current["humidity"], "type": "number"},
            {"key": "Wind (km/h)", "value": current["windKmh"], "type": "number"},
            {"key": "Wind direction", "value": current["windDirection"]},
            {"key": "Visibility (km)", "value": current["visibilityKm"], "type": "number"},
            {"key": "Pressure (hPa)", "value": current["pressureHpa"], "type": "number"},
        ]
    except Exception as exc:  # noqa: BLE001 - fetch failed, non-2xx, or an unusable answer
        progress.fail()
        out.error(f"Error: failed to fetch weather data: {exc}")
        return 1
    progress.done()
    out.heading(heading, level=2)
    out.key_value(entries)
    return 0


async def _write_forecast(out: CliOutput, location: str, fetch: Optional[WeatherFetch] = None) -> int:
    """Output v2: a progress, a heading ``3-day forecast for <area>, <country>`` and a table Date, Condition, Min
    (\u00b0C), Max (\u00b0C), Rain (%)."""
    progress = out.progress(f"Fetching the forecast for {location}")
    try:
        forecast = map_weather_forecast(await asyncio.to_thread(_lookup, fetch, location), location)
        heading = f"3-day forecast for {forecast['location']}"
        rows = [[d["date"], d["condition"], d["minC"], d["maxC"], d["rain"]] for d in forecast["days"]]
    except Exception as exc:  # noqa: BLE001
        progress.fail()
        out.error(f"Error: failed to fetch forecast data: {exc}")
        return 1
    progress.done()
    out.heading(heading, level=2)
    out.table(rows, [
        col.text("Date"), col.text("Condition"), col.number("Min (\u00b0C)", "min"), col.number("Max (\u00b0C)", "max"),
        col.number("Rain (%)", "rain"),
    ])
    return 0


_location_param = CliCommandParameterDescriptor(
    name="location",
    description="Location to get weather for (city name)",
    required=False,
    type="string",
    aliases=["-l"],
    default_value="London",
    examples=["Paris", "New York"],
)


class _WeatherCurrentProcessor(CliCommandProcessor):
    """Processor for the ``weather current`` sub-command."""

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION, fetch: Optional[WeatherFetch] = None) -> None:
        self._default = default
        self._fetch = fetch

    @property
    def command(self) -> str:
        return "current"

    @property
    def description(self) -> str:
        return "Shows current weather conditions"

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("weather current Berlin", "Current weather in Berlin"),
        ]

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [_location_param]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await _write_current(out, _get_location(command, self._default), self._fetch)


class _WeatherForecastProcessor(CliCommandProcessor):
    """Processor for the ``weather forecast`` sub-command."""

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION, fetch: Optional[WeatherFetch] = None) -> None:
        self._default = default
        self._fetch = fetch

    @property
    def command(self) -> str:
        return "forecast"

    @property
    def description(self) -> str:
        return "Shows a 3-day weather forecast"

    @property
    def aliases(self) -> list[str]:
        return ["fc"]

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("weather forecast Tokyo", "Three-day forecast for Tokyo"),
        ]

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [_location_param]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await _write_forecast(out, _get_location(command, self._default), self._fetch)


class _CliWeatherCommandProcessor(CliCommandProcessor):
    """Root processor for the ``weather`` command with sub-commands."""
    read_only = True

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION, fetch: Optional[WeatherFetch] = None) -> None:
        self._default = default
        self._fetch = fetch
        self._subs: list[ICliCommandProcessor] = [
            _WeatherCurrentProcessor(default, fetch), _WeatherForecastProcessor(default, fetch),
        ]

    @property
    def command(self) -> str:
        return "weather"

    @property
    def description(self) -> str:
        return "Shows weather information for a location"

    @property
    def module(self) -> str:
        return "weather"

    @property
    def icon(self) -> str:
        return "🌤"

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("weather London", "Current weather in London"),
            CliCommandExample("weather forecast --location Paris", "Three-day forecast for Paris"),
        ]

    @property
    def documentation(self) -> str:
        return (
            "Weather from Open-Meteo, fetched by the server. Give the place as the value or with --location; the default is "
            f"{_resolve(self._default)} (the plugin's setting defaultLocation)."
        )

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [_location_param]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await _write_current(out, _get_location(command, self._default), self._fetch)


class WeatherModule(CliModule):
    """CLI module that registers the weather command and its sub-commands.  ``default_location``: the place when a
    command names none (a text, or a function read on every command; default London). ``fetch``: how Open-Meteo's JSON
    is fetched for a URL (default: over HTTP)."""

    def __init__(
        self, default_location: WeatherLocation = DEFAULT_WEATHER_LOCATION, fetch: Optional[WeatherFetch] = None,
    ) -> None:
        self._processor = _CliWeatherCommandProcessor(default_location, fetch)

    @property
    def name(self) -> str:
        return "weather"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Provides weather information commands"

    @property
    def icon(self) -> str | None:
        return "🌤️"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return [self._processor]
