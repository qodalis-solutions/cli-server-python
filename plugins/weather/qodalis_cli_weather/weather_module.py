"""Weather CLI module providing current conditions and forecast commands."""

from __future__ import annotations

import asyncio

import math
import urllib.error
import urllib.parse
import urllib.request
import json
from typing import Any, Callable, Sequence, Union

from qodalis_cli import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
    get_positional_text,
)
from qodalis_cli_server_abstractions import CliCommandExample, CliOutput, col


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


def _fetch_weather_data(location: str) -> dict:
    """Fetch weather data from wttr.in for the given location (a non-2xx answer raises ``HTTP <status>: <reason>``)."""
    url = f"https://wttr.in/{urllib.parse.quote(location)}?format=j1"
    req = urllib.request.Request(url, headers={"User-Agent": "qodalis-cli/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from None


def _number(value: Any) -> Any:
    """A wttr.in number (sent as a string) as a number; ``None`` when it is not a finite number."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return int(n) if n.is_integer() else n


def _area(data: dict) -> str:
    area = data["nearest_area"][0]
    return f"{area['areaName'][0]['value']}, {area['country'][0]['value']}"


async def _write_current(out: CliOutput, location: str) -> int:
    """Output v2: a progress, a heading ``Weather for <area>, <country>`` and a typed key-value of the conditions."""
    progress = out.progress(f"Fetching the weather for {location}")
    try:
        data = await asyncio.to_thread(_fetch_weather_data, location)
        current = data["current_condition"][0]
        heading = f"Weather for {_area(data)}"
        entries = [
            {"key": "Condition", "value": current["weatherDesc"][0]["value"]},
            {"key": "Temperature (\u00b0C)", "value": _number(current["temp_C"]), "type": "number"},
            {"key": "Feels like (\u00b0C)", "value": _number(current["FeelsLikeC"]), "type": "number"},
            {"key": "Humidity (%)", "value": _number(current["humidity"]), "type": "number"},
            {"key": "Wind (km/h)", "value": _number(current["windspeedKmph"]), "type": "number"},
            {"key": "Wind direction", "value": current["winddir16Point"]},
            {"key": "Visibility (km)", "value": _number(current["visibility"]), "type": "number"},
            {"key": "Pressure (hPa)", "value": _number(current["pressure"]), "type": "number"},
        ]
    except Exception as exc:  # noqa: BLE001 - fetch failed, non-2xx, or a field missing
        progress.fail()
        out.error(f"Error: failed to fetch weather data: {exc}")
        return 1
    progress.done()
    out.heading(heading, level=2)
    out.key_value(entries)
    return 0


async def _write_forecast(out: CliOutput, location: str) -> int:
    """Output v2: a progress, a heading ``3-day forecast for <area>, <country>`` and a table Date, Condition, Min
    (\u00b0C), Max (\u00b0C), Rain (%)."""
    progress = out.progress(f"Fetching the forecast for {location}")
    try:
        data = await asyncio.to_thread(_fetch_weather_data, location)
        heading = f"3-day forecast for {_area(data)}"
        rows = [
            [
                day["date"], day["hourly"][4]["weatherDesc"][0]["value"], _number(day["mintempC"]),
                _number(day["maxtempC"]), _number(day["hourly"][4]["chanceofrain"]),
            ]
            for day in data["weather"]
        ]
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

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION) -> None:
        self._default = default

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
        return await _write_current(out, _get_location(command, self._default))


class _WeatherForecastProcessor(CliCommandProcessor):
    """Processor for the ``weather forecast`` sub-command."""

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION) -> None:
        self._default = default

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
        return await _write_forecast(out, _get_location(command, self._default))


class _CliWeatherCommandProcessor(CliCommandProcessor):
    """Root processor for the ``weather`` command with sub-commands."""

    def __init__(self, default: WeatherLocation = DEFAULT_WEATHER_LOCATION) -> None:
        self._default = default
        self._subs: list[ICliCommandProcessor] = [_WeatherCurrentProcessor(default), _WeatherForecastProcessor(default)]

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
            "Weather from wttr.in, fetched by the server. Give the place as the value or with --location; the default is "
            f"{_resolve(self._default)} (the plugin's setting defaultLocation)."
        )

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [_location_param]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await _write_current(out, _get_location(command, self._default))


class WeatherModule(CliModule):
    """CLI module that registers the weather command and its sub-commands.  ``default_location``: the place when a
    command names none (a text, or a function read on every command; default London)."""

    def __init__(self, default_location: WeatherLocation = DEFAULT_WEATHER_LOCATION) -> None:
        self._processor = _CliWeatherCommandProcessor(default_location)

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
