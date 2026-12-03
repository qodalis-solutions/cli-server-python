"""The weather data: the wttr.in fetch, the one mapping of its JSON to the API's objects (used by the commands and
the routes) and the routes' cache."""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional

#: Fetches wttr.in's JSON (``format=j1``) for a place; raises on a failure (``HTTP <status>: <reason>``).
WeatherFetch = Callable[[str], Any]

#: How long the routes keep an answer, and for how many places at most (the oldest is dropped).
WEATHER_CACHE_TTL_SECONDS = 600
WEATHER_CACHE_MAX_PLACES = 100


def fetch_weather_data(location: str) -> Any:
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
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return int(n) if n.is_integer() else n


def _text(value: Any) -> Optional[str]:
    """A non-blank text; ``None`` otherwise."""
    return value if isinstance(value, str) and value.strip() else None


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else None


def _value(value: Any) -> Optional[str]:
    """``[{"value": "..."}]`` (wttr.in's texts) as the text; ``None`` when absent or blank."""
    item = _first(value)
    return _text(item.get("value")) if isinstance(item, dict) else None


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_OBSERVATION = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{1,2}):(\d{2}) (AM|PM)", re.IGNORECASE)


def _is_observation_time(value: Any) -> bool:
    """wttr.in's ``localObsDateTime`` (``2026-12-03 11:15 AM``) naming a real date and time."""
    match = _OBSERVATION.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        return False
    year, month, day, hour, minute = (int(g) for g in match.groups()[:5])
    try:
        date(year, month, day)
    except ValueError:
        return False
    return 1 <= hour <= 12 and minute <= 59


def map_weather(data: Any, query: str, fetched_at: Optional[datetime] = None) -> dict[str, dict[str, Any]]:
    """wttr.in's JSON as ``{"current": ..., "forecast": ...}``: the objects of ``GET /weather/current`` and
    ``GET /weather/forecast`` (every day wttr.in sent), the values the commands print. ``observedAt`` is
    ``fetched_at`` (default now) in UTC when wttr.in gives an observation time that parses (``localObsDateTime``
    carries no zone, so only its presence counts), else ``None``. ``ValueError`` when the answer is unusable (no area
    name, current conditions or days)."""
    area = _first(data.get("nearest_area")) if isinstance(data, dict) else None
    name = _value(area.get("areaName")) if isinstance(area, dict) else None
    current = _first(data.get("current_condition")) if isinstance(data, dict) else None
    days = data.get("weather") if isinstance(data, dict) else None
    if not name or not isinstance(current, dict) or not isinstance(days, list):
        raise ValueError("unexpected answer from wttr.in")
    country = _value(area.get("country"))
    location = f"{name}, {country}" if country else name
    fetched_at = fetched_at or datetime.now(timezone.utc)

    def day_of(day: Any) -> dict[str, Any]:
        day = day if isinstance(day, dict) else {}
        hourly = day.get("hourly")
        noon = hourly[4] if isinstance(hourly, list) and len(hourly) > 4 and isinstance(hourly[4], dict) else {}
        when = day.get("date")
        return {
            "date": "" if when is None else str(when),
            "condition": _value(noon.get("weatherDesc")),
            "minC": _number(day.get("mintempC")),
            "maxC": _number(day.get("maxtempC")),
            "rain": _number(noon.get("chanceofrain")),
        }

    return {
        "current": {
            "query": query,
            "location": location,
            "condition": _value(current.get("weatherDesc")),
            "temperatureC": _number(current.get("temp_C")),
            "feelsLikeC": _number(current.get("FeelsLikeC")),
            "humidity": _number(current.get("humidity")),
            "windKmh": _number(current.get("windspeedKmph")),
            "windDirection": _text(current.get("winddir16Point")),
            "visibilityKm": _number(current.get("visibility")),
            "pressureHpa": _number(current.get("pressure")),
            "observedAt": _iso_utc(fetched_at) if _is_observation_time(current.get("localObsDateTime")) else None,
        },
        "forecast": {"query": query, "location": location, "days": [day_of(d) for d in days]},
    }


class WeatherCache:
    """The routes' answers per place (lower-cased, trimmed) for ``ttl`` seconds, at most ``max_places`` (the oldest
    dropped); one wttr.in call serves both routes."""

    def __init__(
        self,
        ttl: float = WEATHER_CACHE_TTL_SECONDS,
        max_places: int = WEATHER_CACHE_MAX_PLACES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._max = max_places
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, Any, datetime]] = OrderedDict()

    @staticmethod
    def key(location: str) -> str:
        return location.strip().lower()

    def get(self, location: str) -> Optional[tuple[Any, datetime]]:
        key = self.key(location)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() - entry[0] >= self._ttl:
            del self._entries[key]
            return None
        return entry[1], entry[2]

    def set(self, location: str, data: Any, fetched_at: datetime) -> None:
        key = self.key(location)
        self._entries.pop(key, None)
        self._entries[key] = (self._clock(), data, fetched_at)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)
