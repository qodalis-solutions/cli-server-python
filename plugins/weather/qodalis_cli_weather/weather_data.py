"""The weather data: Open-Meteo's geocoding and forecast fetched, mapped to the objects the commands print and the REST
API returns (one mapping for both), and the API's in-memory cache.

The behaviour is that of the Node plugin (``plugins/weather/weather-data.ts``): the shared fixtures
(``plugins/weather/fixtures``) hold the answers both must produce."""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

#: Fetches the JSON of a URL (Open-Meteo's geocoding or forecast); raises on a failure (``HTTP <status>: <reason>``).
WeatherFetch = Callable[[str], Any]

#: How long the routes keep an answer, and for how many places at most (the oldest is dropped).
WEATHER_CACHE_TTL_SECONDS = 600
WEATHER_CACHE_MAX_PLACES = 100

#: Days of the forecast the plugin asks for (and the API's maximum).
WEATHER_FORECAST_DAYS = 3

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_PARAMS = (
    "current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,"
    "wind_direction_10m,pressure_msl,visibility"
    "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    "&timezone=auto&forecast_days=3&wind_speed_unit=kmh"
)

#: WMO weather codes as text.
WMO_CONDITIONS: dict[int, str] = {
    0: "Clear",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Freezing fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Light freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light rain shower",
    81: "Rain shower",
    82: "Heavy rain shower",
    85: "Light snow shower",
    86: "Heavy snow shower",
    95: "Thunderstorm",
    96: "Thunderstorm with light hail",
    99: "Thunderstorm with heavy hail",
}

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

_COORDINATES = re.compile(r"^\s*(-?[0-9]+(?:\.[0-9]+)?)\s*,\s*(-?[0-9]+(?:\.[0-9]+)?)\s*$")
_LOCAL_TIME = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})$")


class PlaceNotFoundError(Exception):
    """The place is unknown to the geocoder; the API answers 404 for it."""

    def __init__(self, place: str) -> None:
        super().__init__(f"place not found: {place}")


@dataclass
class WeatherAnswer:
    """The place Open-Meteo's geocoder found (or the coordinates as asked) and the forecast for it."""

    #: ``name`` of the geocoding result (for a coordinate place the text as asked).
    name: str
    #: ``country`` of the geocoding result; ``None`` for a coordinate place or a result without one.
    country: Optional[str]
    #: Open-Meteo's forecast answer (``current``, ``daily``, ``utc_offset_seconds``).
    data: Any
    fetched_at: datetime


# -- numbers as JavaScript prints them --------------------------------------------------------------------------


def js_number_string(value: float) -> str:
    """``value`` as JavaScript's ``String(number)``: the shortest text that reads back as the same number, no trailing
    ``.0`` (``51.5``, ``2``, ``-0.12``), ``-0`` as ``0``, exponent form below 1e-6 and from 1e21."""
    x = float(value)
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    _, digit_tuple, exponent = Decimal(repr(abs(x))).normalize().as_tuple()
    digits = "".join(str(d) for d in digit_tuple)
    k = len(digits)
    n = k + int(exponent)  # the decimal point sits after the n-th digit
    if k <= n <= 21:
        text = digits + "0" * (n - k)
    elif 0 < n <= 21:
        text = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        text = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mantissa = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
        text = f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + text


def _js_string(value: Any) -> str:
    """JavaScript's ``String(value)`` for the JSON values a forecast's date can be."""
    if isinstance(value, str):
        return value
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return js_number_string(value)
    if isinstance(value, list):
        return ",".join("" if v is None else _js_string(v) for v in value)
    return "[object Object]"


def num(value: Any) -> Any:
    """A finite number (whole numbers as ``int``, so they print without ``.0``), else ``None``; numbers sent as strings
    are not accepted."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer() and abs(value) < 1e21:
            return int(value)
    return value


def _text(value: Any) -> Optional[str]:
    """A non-blank text; ``None`` otherwise."""
    return value if isinstance(value, str) and value.strip() != "" else None


def _round(value: Any, digits: int = 0) -> Any:
    """Rounded half away from zero to a whole number (or to ``digits`` decimals); ``None`` when ``value`` is not a
    finite number; ``-0`` is ``0``."""
    n = num(value)
    if n is None:
        return None
    f = 10 ** digits
    scaled = abs(n) * f
    floor = math.floor(scaled)
    rounded = floor + 1 if scaled - floor >= 0.5 else floor  # JavaScript's Math.round of a non-negative number
    sign = (n > 0) - (n < 0)
    result = sign * rounded / f
    if result == 0:
        return 0
    return num(float(result))


def _get(obj: Any, key: str) -> Any:
    """``obj[key]`` of a JSON object, ``None`` for anything else (JavaScript's ``undefined``)."""
    return obj.get(key) if isinstance(obj, dict) else None


def _at(daily: Any, key: str, i: int) -> Any:
    column = _get(daily, key)
    return column[i] if isinstance(column, list) and i < len(column) else None


# -- fetching ---------------------------------------------------------------------------------------------------


def fetch_json(url: str) -> Any:
    """The JSON of a URL (header ``User-Agent: qodalis-cli/1.0``); a non-2xx answer raises ``HTTP <status>: <reason>``."""
    req = urllib.request.Request(url, headers={"User-Agent": "qodalis-cli/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from None


def parse_coordinates(place: str) -> Optional[tuple[float, float]]:
    """``<lat>,<lon>`` (decimal numbers, lat in [-90, 90], lon in [-180, 180]) as numbers; ``None`` for any other place."""
    match = _COORDINATES.match(place)
    if not match:
        return None
    latitude, longitude = float(match.group(1)), float(match.group(2))
    return (latitude, longitude) if abs(latitude) <= 90 and abs(longitude) <= 180 else None


def _encode_component(value: str) -> str:
    """JavaScript's ``encodeURIComponent``."""
    return urllib.parse.quote(value, safe="-_.!~*'()")


def _pick_result(results: list[Any], qualifier: str) -> Any:
    """The geocoding result for a qualifier: without one the first, else the first whose ``country``, ``country_code``
    or ``admin1`` equals it (case-insensitive), else the first."""
    if qualifier:
        q = qualifier.lower()
        for r in results:
            if any(isinstance(v, str) and v.lower() == q for v in (_get(r, "country"), _get(r, "country_code"), _get(r, "admin1"))):
                return r
    return results[0]


def fetch_weather_answer(place: str, fetch: Optional[WeatherFetch] = None) -> WeatherAnswer:
    """Geocodes ``place`` with Open-Meteo, then fetches the forecast; raises :class:`PlaceNotFoundError` for an unknown
    place, another exception for a failed request or an answer that cannot be mapped.  The place is split at its first
    comma into a name and a qualifier (``Paris, France``); a ``<lat>,<lon>`` place is not geocoded."""
    get_json = fetch or fetch_json
    asked = place.strip()
    coordinates = parse_coordinates(asked)
    if coordinates:
        latitude, longitude = coordinates
        name, country = asked, None
    else:
        comma = asked.find(",")
        given = (asked if comma < 0 else asked[:comma]).strip()
        qualifier = "" if comma < 0 else asked[comma + 1:].strip()
        geo = get_json(f"{GEOCODING_URL}?name={_encode_component(given)}&count=10&language=en&format=json")
        raw = _get(geo, "results")
        results = [r for r in raw if isinstance(r, (dict, list))] if isinstance(raw, list) else []
        if not results:
            raise PlaceNotFoundError(asked)
        hit = _pick_result(results, qualifier)
        latitude, longitude = num(_get(hit, "latitude")), num(_get(hit, "longitude"))
        if latitude is None or longitude is None:
            raise ValueError("unexpected answer from Open-Meteo")
        name, country = _text(_get(hit, "name")) or given, _text(_get(hit, "country"))
    data = get_json(
        f"{FORECAST_URL}?latitude={js_number_string(latitude)}&longitude={js_number_string(longitude)}&{FORECAST_PARAMS}"
    )
    check_weather_data(data)
    return WeatherAnswer(name, country, data, datetime.now(timezone.utc))


def check_weather_data(data: Any) -> None:
    """Raises when the JSON lacks what the mapping reads (the current conditions and the forecast days)."""
    current = _get(data, "current")
    if not isinstance(current, (dict, list)) or not isinstance(_get(_get(data, "daily"), "time"), list):
        raise ValueError("unexpected answer from Open-Meteo")


# -- mapping ----------------------------------------------------------------------------------------------------


def weather_place(answer: WeatherAnswer) -> str:
    """``Paris, France`` (``Paris`` when the place has no country)."""
    return f"{answer.name}, {answer.country}" if answer.country else answer.name


def _condition(code: Any) -> Optional[str]:
    n = num(code)
    return None if n is None else WMO_CONDITIONS.get(n)


def _compass(degrees: Any) -> Optional[str]:
    n = num(degrees)
    if n is None:
        return None
    return COMPASS[math.floor(n / 22.5 + 0.5) % 16]


def _observed_at(time_text: Any, offset_seconds: Any) -> Optional[str]:
    """``current.time`` (local ``YYYY-MM-DDTHH:MM``) minus the UTC offset, as ISO 8601 UTC with whole seconds; ``None``
    when it cannot be parsed (a year below 100 counts as 19xx, like JavaScript's ``Date.UTC``)."""
    match = _LOCAL_TIME.match(time_text.strip()) if isinstance(time_text, str) else None
    if not match:
        return None
    year, month, day, hour, minute = (int(g) for g in match.groups())
    if year < 100:
        year += 1900
    try:
        local = datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None
    if hour > 23 or minute > 59:
        return None
    offset = num(offset_seconds) or 0
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    local_ms = int((local - epoch) / timedelta(milliseconds=1)) + (hour * 60 + minute) * 60000
    seconds = math.trunc(local_ms - offset * 1000) // 1000
    return (epoch + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def map_current_weather(answer: WeatherAnswer, query: str) -> dict[str, Any]:
    """The current conditions of an answer (``GET /weather/current``, ``weather current``)."""
    data = answer.data
    current = _get(data, "current")
    current = current if isinstance(current, dict) else {}
    visibility = num(current.get("visibility"))
    return {
        "query": query,
        "location": weather_place(answer),
        "condition": _condition(current.get("weather_code")),
        "temperatureC": _round(current.get("temperature_2m")),
        "feelsLikeC": _round(current.get("apparent_temperature")),
        "humidity": _round(current.get("relative_humidity_2m")),
        "windKmh": _round(current.get("wind_speed_10m")),
        "windDirection": _compass(current.get("wind_direction_10m")),
        "visibilityKm": None if visibility is None else _round(visibility / 1000, 1),
        "pressureHpa": _round(current.get("pressure_msl")),
        "observedAt": _observed_at(current.get("time"), _get(data, "utc_offset_seconds")),
    }


def map_weather_forecast(answer: WeatherAnswer, query: str, days: int = WEATHER_FORECAST_DAYS) -> dict[str, Any]:
    """The first ``days`` days of an answer's forecast (``GET /weather/forecast``, ``weather forecast``)."""
    daily = _get(answer.data, "daily")
    daily = daily if isinstance(daily, dict) else {}
    dates = daily.get("time") if isinstance(daily.get("time"), list) else []
    return {
        "query": query,
        "location": weather_place(answer),
        "days": [
            {
                "date": "" if date is None else _js_string(date),
                "condition": _condition(_at(daily, "weather_code", i)),
                "minC": _round(_at(daily, "temperature_2m_min", i)),
                "maxC": _round(_at(daily, "temperature_2m_max", i)),
                "rain": num(_at(daily, "precipitation_probability_max", i)),
            }
            for i, date in enumerate(dates[:days])
        ],
    }


class WeatherCache:
    """The routes' answers per place (lower-cased, trimmed) for ``ttl`` seconds, at most ``max_places`` (the oldest
    dropped); one lookup serves both routes."""

    def __init__(
        self,
        ttl: float = WEATHER_CACHE_TTL_SECONDS,
        max_places: int = WEATHER_CACHE_MAX_PLACES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._max = max_places
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, WeatherAnswer]] = OrderedDict()
        self.shared: Any = None

    def use_cache(self, shared: Any) -> None:
        """Keeps the answers in the server's cache instead (the namespace ``weather``: key ``place:<lower-cased place>``, the same lifetime, one fetch at a
        time per place, failures not kept; the server's limits apply).  Without it, the small cache below serves a standalone use of the router."""
        self.shared = shared

    async def fetch_shared(self, location: str, produce: Callable[[], Any]) -> WeatherAnswer:
        """The answer from the server's cache, or made by ``produce()`` (an awaitable of a :class:`WeatherAnswer`) once for concurrent callers."""
        from urllib.parse import quote

        from qodalis_cli_server_abstractions.cache import CliCacheOptions

        async def make() -> dict:
            answer = await produce()
            return {"name": answer.name, "country": answer.country, "data": answer.data, "fetchedAt": answer.fetched_at.isoformat()}

        text = quote(self.key(location), safe="!~*()" + chr(39))
        if len(text) > 400:  # a cache key is at most 512 characters: a long place goes by its hash
            import hashlib

            text = "sha256-" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        kept = await self.shared.get_or_create(f"place:{text}", make, CliCacheOptions(ttl=max(1, round(self._ttl))))
        return WeatherAnswer(name=kept["name"], country=kept["country"], data=kept["data"], fetched_at=datetime.fromisoformat(kept["fetchedAt"]))

    @staticmethod
    def key(location: str) -> str:
        return location.strip().lower()

    def get(self, location: str) -> Optional[WeatherAnswer]:
        key = self.key(location)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() - entry[0] >= self._ttl:
            del self._entries[key]
            return None
        return entry[1]

    def set(self, location: str, answer: WeatherAnswer) -> None:
        key = self.key(location)
        self._entries.pop(key, None)
        self._entries[key] = (self._clock(), answer)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)
