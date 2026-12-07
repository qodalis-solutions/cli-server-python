"""The weather plugin's API (``/api/v1/qcli/weather``): ``GET /current`` and ``GET /forecast``, cached per place
(400 for a place over 100 characters or ``days`` not 1-3, 404 for a place that is not found, 502 when Open-Meteo fails).
Like the commands, the routes need a signed-in caller on a protected server and no specific permission (the users
plugin protects every ``/api/`` path)."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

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
WEATHER_API_PREFIX = "/api/v1/qcli/weather"
#: The longest ``location`` the routes take.
MAX_LOCATION_LENGTH = 100

LOCATION_TOO_LONG = f"location is too long ({MAX_LOCATION_LENGTH} characters at most)"
INVALID_DAYS = "days must be a number from 1 to 3"
FETCH_FAILED = "failed to fetch weather data: {}"

_DAYS = re.compile(r"[0-9]+")


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def create_weather_router(
    default_location: Callable[[], str],
    fetch: WeatherFetch,
    cache: WeatherCache,
) -> APIRouter:
    """The routes; ``default_location`` is read on every request without a ``location``."""
    router = APIRouter()

    def place_of(request: Request) -> str | JSONResponse:
        given = request.query_params.getlist("location")
        location = given[0].strip() if len(given) == 1 else ""  # a repeated location counts as none
        if len(location) > MAX_LOCATION_LENGTH:
            return _error(400, LOCATION_TOO_LONG)
        return location or default_location()

    #: Fetches running per place (the cache's key): requests for a place being fetched wait for that fetch.
    pending: dict[str, asyncio.Task[WeatherAnswer]] = {}

    async def fetched(place: str) -> WeatherAnswer:
        # an unusable answer raises in the lookup and is not cached
        answer = await asyncio.to_thread(fetch_weather_answer, place, fetch)
        cache.set(place, answer)
        return answer

    async def lookup(place: str) -> WeatherAnswer | JSONResponse:
        try:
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
        except PlaceNotFoundError as exc:
            return _error(404, str(exc))
        except Exception as exc:  # noqa: BLE001 - fetch failed, non-2xx, or an unusable answer
            return _error(502, FETCH_FAILED.format(exc))

    @router.get("/current")
    async def current(request: Request) -> Any:
        place = place_of(request)
        if isinstance(place, JSONResponse):
            return place
        answer = await lookup(place)
        return answer if isinstance(answer, JSONResponse) else map_current_weather(answer, place)

    @router.get("/forecast")
    async def forecast(request: Request) -> Any:
        place = place_of(request)
        if isinstance(place, JSONResponse):
            return place
        # Missing: 3; anything else must be 1 to 3 in digits (blank, 1.5 or a repeated days is 400)
        given = request.query_params.getlist("days")
        if not given:
            days = 3
        elif len(given) == 1 and _DAYS.fullmatch(given[0].strip()) and 1 <= int(given[0].strip()) <= 3:
            days = int(given[0].strip())
        else:
            return _error(400, INVALID_DAYS)
        answer = await lookup(place)
        return answer if isinstance(answer, JSONResponse) else map_weather_forecast(answer, place, days)

    return router
