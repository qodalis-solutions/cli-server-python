"""The weather plugin's API (``/api/v1/qcli/weather``): ``GET /current`` and ``GET /forecast``, cached per place.
Like the commands, the routes need a signed-in caller on a protected server and no specific permission (the users
plugin protects every ``/api/`` path)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .weather_data import WeatherCache, WeatherFetch, map_weather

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
    pending: dict[str, asyncio.Task[tuple[Any, datetime]]] = {}

    async def fetched(place: str) -> tuple[Any, datetime]:
        data = await asyncio.to_thread(fetch, place)
        fetched_at = datetime.now(timezone.utc)
        map_weather(data, place, fetched_at)  # an unusable answer raises here and is not cached
        cache.set(place, data, fetched_at)
        return data, fetched_at

    async def report(place: str) -> dict[str, dict[str, Any]] | JSONResponse:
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
            return map_weather(answer[0], place, answer[1])
        except Exception as exc:  # noqa: BLE001 - fetch failed, non-2xx, or an unusable answer
            return _error(502, FETCH_FAILED.format(exc))

    @router.get("/current")
    async def current(request: Request) -> Any:
        place = place_of(request)
        if isinstance(place, JSONResponse):
            return place
        result = await report(place)
        return result if isinstance(result, JSONResponse) else result["current"]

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
        result = await report(place)
        if isinstance(result, JSONResponse):
            return result
        body = result["forecast"]
        return {**body, "days": body["days"][:days]}

    return router
