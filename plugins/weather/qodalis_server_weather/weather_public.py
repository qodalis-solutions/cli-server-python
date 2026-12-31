"""The anonymous forecast of the weather plugin, for the block ``weather:forecast`` of the site plugin (and anything else on a public page; the Node plugin's
``weather-public.ts``): ``GET /api/qd/weather/public/forecast?city=&units=metric|imperial``.  It reads the same cache as the API (answers per place for 10
minutes), so a page of visitors costs Open-Meteo one request per place per cache lifetime; each address may ask 60 times a minute and everybody together at most
30 lookups a minute.  No credentials; the answer carries ``Access-Control-Allow-Origin`` only for the exact origin of a site served on its own host name."""

from __future__ import annotations

import inspect
import re
import time
import unicodedata
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Optional, Union

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from qodalis_server_abstractions.client_address import ip_key

from .weather_api import _JS_TRIM
from .weather_data import PlaceNotFoundError, WeatherAnswer, map_weather_forecast

#: The address the route is mounted at (also the ``publicRoutes`` entry of the block pack).
WEATHER_PUBLIC_PREFIX = "/api/qd/weather/public"
#: The longest city the public route accepts (UTF-16 code units, like the Node plugin).
MAX_PUBLIC_CITY_LENGTH = 100
#: Requests per address and minute.
PUBLIC_REQUESTS_PER_MINUTE = 60
#: The most upstream lookups (cache misses) the route makes a minute for everybody together.
UPSTREAM_CALLS_PER_MINUTE = 30
MAX_TRACKED_ADDRESSES = 5000
CACHE_ENTRIES = 500
CACHE_SECONDS = 10 * 60

_SPACES = re.compile(r"\s+")
_ALLOWED_PUNCTUATION = " .,'\u2019-"


def _to_f(celsius: Optional[float]) -> Optional[int]:
    """Celsius to Fahrenheit rounded like JavaScript's ``Math.round`` (halves go up)."""
    if celsius is None:
        return None
    value = celsius * 9 / 5 + 32
    return int(value // 1 + (1 if value - value // 1 >= 0.5 else 0))


def valid_city(city: str) -> bool:
    """A city the route accepts: Unicode letters, marks, spaces and ``- ' . ,`` (no digits, no other punctuation), starting with a letter or mark."""
    if not city or unicodedata.category(city[0])[0] not in ("L", "M"):
        return False
    return all(unicodedata.category(ch)[0] in ("L", "M") or ch in _ALLOWED_PUNCTUATION for ch in city)


def normal_city(city: str) -> str:
    """What a city is looked up and cached by: trimmed, case folded, spaces collapsed."""
    return _SPACES.sub(" ", city.strip(_JS_TRIM)).lower()


def request_address(request: Request, trust_proxy: Any = None) -> Optional[str]:
    """The address of the visitor as the server resolves it everywhere (``X-Forwarded-For`` behind the trusted proxy hops of ``trust_proxy``, else the socket peer; Node's
    ``req.ip``).  ``trust_proxy``: the setting itself, or a function that reads it (the route lives in an app of its own, the setting is the host's)."""
    from qodalis_server.shell_security import forwarded_client_ip

    trusted = trust_proxy() if callable(trust_proxy) else trust_proxy
    if trusted is None:
        trusted = getattr(getattr(request.app, "state", None), "qd_trust_proxy_hops", False)
    forwarded = forwarded_client_ip(request.headers, trusted)
    return forwarded or (request.client.host if request.client else None)


def address_key(ip: Optional[str]) -> str:
    """The address a limit counts: the shared ``ip_key`` of the abstractions (an IPv6 address by its /56, an IPv4-mapped one as IPv4)."""
    return ip_key(ip) or "unknown"


def create_minute_limiter(limit: int, now: Callable[[], float] = time.monotonic) -> Callable[[str], bool]:
    """A sliding-minute limiter per key (in memory, capped): ``allowed(key)`` is False once ``limit`` requests were made in the last 60 seconds."""
    hits: "OrderedDict[str, list[float]]" = OrderedDict()

    def allowed(key: str) -> bool:
        t = now()
        recent = [at for at in hits.get(key, []) if t - at < 60]
        if len(recent) >= limit:
            hits[key] = recent
            return False
        recent.append(t)
        hits.pop(key, None)
        hits[key] = recent
        if len(hits) > MAX_TRACKED_ADDRESSES:
            hits.popitem(last=False)
        return True

    return allowed


def create_weather_public_router(
    answer_of: Callable[[str], Awaitable[WeatherAnswer]],
    *,
    limit_per_minute: int = PUBLIC_REQUESTS_PER_MINUTE,
    upstream_per_minute: int = UPSTREAM_CALLS_PER_MINUTE,
    now: Callable[[], float] = time.monotonic,
    enabled: Optional[Callable[[], bool]] = None,
    origin_allowed: Optional[Callable[[str], Union[bool, Awaitable[bool]]]] = None,
    trust_proxy: Any = None,
) -> APIRouter:
    """The route.  ``answer_of(city)`` is the plugin's shared lookup (it raises ``PlaceNotFoundError`` for a place that is not found); ``enabled``: the route answers
    only while this is true (the block pack is registered and not switched off in the site builder; default always); ``origin_allowed(origin)``: whether a page of the origin
    (``https://www.example.com``) may read the route (a site served on its own host name); no CORS header is sent otherwise.  ``trust_proxy``: the host's setting
    (or a function that reads it) for the address of a visitor; the limit counts :func:`address_key` of it."""
    router = APIRouter()
    allowed = create_minute_limiter(limit_per_minute, now)
    upstream = create_minute_limiter(upstream_per_minute, now)
    answers: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()  # key -> (when, forecast or None for a place that is not found)

    def remember(key: str, value: tuple[float, Any]) -> None:
        answers.pop(key, None)
        answers[key] = value
        if len(answers) > CACHE_ENTRIES:
            answers.popitem(last=False)

    async def reply(request: Request, status: int, body: Any, cache_control: str = "no-store") -> JSONResponse:
        headers = {"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff", "Vary": "Origin"}
        # No CORS by default: the block runs on the server's own origin.  A site on its own host name may read it, and only that origin.
        origin = request.headers.get("origin")
        if origin and origin_allowed is not None:
            try:
                ok = origin_allowed(origin)
                if inspect.isawaitable(ok):
                    ok = await ok
            except Exception:  # noqa: BLE001
                ok = False
            if ok is True:
                headers["Access-Control-Allow-Origin"] = origin
        return JSONResponse(body, status_code=status, headers=headers)

    @router.get("/forecast")
    async def forecast(request: Request) -> Any:
        if enabled is not None and not enabled():
            return JSONResponse({"error": "not found"}, status_code=404)
        if not allowed(address_key(request_address(request, trust_proxy))):
            return await reply(request, 429, {"error": "too many requests"})
        cities = request.query_params.getlist("city")
        given_units = request.query_params.getlist("units")
        if len(cities) != 1 or len(given_units) > 1:
            return await reply(request, 400, {"error": "city is required; city and units are text"})
        city = _SPACES.sub(" ", cities[0].strip(_JS_TRIM))
        if not city or len(city.encode("utf-16-le", "surrogatepass")) // 2 > MAX_PUBLIC_CITY_LENGTH or not valid_city(city):
            return await reply(request, 400, {"error": f"city is a place name of letters, spaces and - ' . , ({MAX_PUBLIC_CITY_LENGTH} characters at most)"})
        units = given_units[0] if given_units and given_units[0] != "" else "metric"
        if units not in ("metric", "imperial"):
            return await reply(request, 400, {"error": "units is metric or imperial"})
        key = normal_city(city)
        hit = answers.get(key)
        if hit is not None and now() - hit[0] >= CACHE_SECONDS:
            hit = None
        if hit is None:
            if not upstream("upstream"):
                # over the cap for everybody together: an older answer is better than none
                hit = answers.get(key)
                if hit is None:
                    return await reply(request, 503, {"error": "the forecast is busy, try again in a minute"})
            else:
                try:
                    hit = (now(), map_weather_forecast(await answer_of(city), city))
                except PlaceNotFoundError:
                    # an unknown place is remembered too (as long as an answer), so a made-up name costs one lookup; a failure of the upstream is not
                    hit = (now(), None)
                except Exception:  # noqa: BLE001 - nothing of the upstream's text is sent
                    return await reply(request, 502, {"error": "the forecast is not available now"})
                remember(key, hit)
        if hit[1] is None:
            return await reply(request, 404, {"error": "place not found"}, "public, max-age=300")
        imperial = units == "imperial"
        days = [{"date": d["date"], "condition": d["condition"], "min": _to_f(d["minC"]) if imperial else d["minC"],
                 "max": _to_f(d["maxC"]) if imperial else d["maxC"], "rain": d["rain"]} for d in hit[1]["days"]]
        return await reply(request, 200, {"location": hit[1]["location"], "units": units, "days": days}, "public, max-age=300")

    return router


class WeatherPublicAsset:
    """The public route as an asset route of the plugin (``asset_routes``: ``prefix`` and ``app``): served outside the authenticated API, without sign-in."""

    def __init__(self, router: APIRouter) -> None:
        self.prefix = WEATHER_PUBLIC_PREFIX
        self.app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        self.app.include_router(router)
