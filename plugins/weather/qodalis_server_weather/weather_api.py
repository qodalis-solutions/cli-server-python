"""The weather plugin's API (``/api/v1/qd/weather``): ``GET /current`` and ``GET /forecast``, cached per place
(400 for a place over 100 characters or ``days`` not 1-3, 404 for a place that is not found, 502 when Open-Meteo fails).
Like the commands, the routes need a signed-in caller on a protected server and no specific permission (the users
plugin protects every ``/api/`` path)."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .weather_data import (
    PlaceNotFoundError,
    WeatherAnswer,
    WeatherCache,
    WeatherFetch,
    fetch_weather_answer,
    map_current_weather,
    map_weather_forecast,
)

#: Where the routes are mounted.
WEATHER_API_PREFIX = "/api/v1/qd/weather"
#: The longest ``location`` the routes take.
MAX_LOCATION_LENGTH = 100

LOCATION_TOO_LONG = f"location is too long ({MAX_LOCATION_LENGTH} characters at most)"
INVALID_DAYS = "days must be a number from 1 to 3"
FETCH_FAILED = "failed to fetch weather data: {}"

#: What JavaScript's ``trim()`` removes.
_JS_TRIM = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_DAYS = re.compile(r"[0-9]+")


def _parse_days(raw: str) -> int | None:
    """``days`` like Node (``/^\\d+$/`` on the trimmed text, then ``Number``): 1 to 3, else ``None``; a huge number of
    digits (Infinity in JavaScript) is out of range, not an error."""
    text = raw.strip(_JS_TRIM)
    if not _DAYS.fullmatch(text):
        return None
    digits = text.lstrip("0")  # leading zeros do not count: "0002" is 2
    return int(digits) if 0 < len(digits) <= 1 and 1 <= int(digits) <= 3 else None


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def make_answer_lookup(fetch: WeatherFetch, cache: WeatherCache) -> Callable[[str], Awaitable[WeatherAnswer]]:
    """``answer_of(place)``: the answer for a place from the cache (the server's, or this one), looked up once at a time per place; raises ``PlaceNotFoundError`` for
    a place Open-Meteo does not know and the fetch's own error for any other failure (nothing unusable is cached).  The routes of the API and the public route share it."""
    #: Fetches running per place (the cache's key): requests for a place being fetched wait for that fetch.
    pending: dict[str, asyncio.Task[WeatherAnswer]] = {}

    async def fetched(place: str) -> WeatherAnswer:
        # an unusable answer raises in the lookup and is not cached
        answer = await asyncio.to_thread(fetch_weather_answer, place, fetch)
        cache.set(place, answer)
        return answer

    async def answer_of(place: str) -> WeatherAnswer:
        if cache.shared is not None:
            return await cache.fetch_shared(place, lambda: asyncio.to_thread(fetch_weather_answer, place, fetch))
        answer = cache.get(place)
        if answer is None:
            key = WeatherCache.key(place)
            task = pending.get(key)
            if task is None:
                task = asyncio.ensure_future(fetched(place))
                pending[key] = task
                task.add_done_callback(lambda _t, k=key: pending.pop(k, None))
            answer = await asyncio.shield(task)
        return answer

    return answer_of


def create_weather_router(
    default_location: Callable[[], str],
    fetch: WeatherFetch,
    cache: WeatherCache,
    answer_lookup: Callable[[str], Awaitable[WeatherAnswer]] | None = None,
) -> APIRouter:
    """The routes; ``default_location`` is read on every request without a ``location``; ``answer_lookup``: the shared lookup of the plugin (default: a new one)."""
    router = APIRouter()

    def place_of(request: Request) -> str | JSONResponse:
        given = request.query_params.getlist("location")
        location = given[0].strip(_JS_TRIM) if len(given) == 1 else ""  # a repeated location counts as none
        if len(location.encode("utf-16-le", "surrogatepass")) // 2 > MAX_LOCATION_LENGTH:  # UTF-16 code units, like JS
            return _error(400, LOCATION_TOO_LONG)
        return location or default_location()

    answer_of = answer_lookup or make_answer_lookup(fetch, cache)

    async def lookup(place: str, mapper: Callable[[WeatherAnswer], Any]) -> Any:
        """The mapped answer for a place, or the error response; a mapping failure is a 502 like a fetch failure."""
        try:
            return mapper(await answer_of(place))
        except PlaceNotFoundError as exc:
            return _error(404, str(exc))
        except Exception as exc:  # noqa: BLE001 - fetch failed, non-2xx, or an unusable answer
            return _error(502, FETCH_FAILED.format(exc))

    @router.get("/current")
    async def current(request: Request) -> Any:
        place = place_of(request)
        if isinstance(place, JSONResponse):
            return place
        return await lookup(place, lambda answer: map_current_weather(answer, place))

    @router.get("/forecast")
    async def forecast(request: Request) -> Any:
        place = place_of(request)
        if isinstance(place, JSONResponse):
            return place
        # Missing: 3; anything else must be 1 to 3 in digits (blank, 1.5 or a repeated days is 400)
        given = request.query_params.getlist("days")
        if not given:
            days = 3
        else:
            days = _parse_days(given[0]) if len(given) == 1 else None
            if days is None:
                return _error(400, INVALID_DAYS)
        return await lookup(place, lambda answer: map_weather_forecast(answer, place, days))

    return router
