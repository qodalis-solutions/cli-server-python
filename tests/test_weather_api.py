"""The weather plugin's API (``/api/v1/qcli/weather``) and Console page: the mapping of Open-Meteo's JSON (commands and
routes), the geocoding lookup, the routes (default place, validation, 404, 502, the cache), their protection on a
protected server, and the page (absent without a build, served from one).  No network: Open-Meteo is a fake fetch.  The
fixtures' scenarios are replayed in ``test_weather_expected.py``."""

from __future__ import annotations

import copy
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from qodalis_cli import CliServerOptions, create_cli_server  # noqa: E402
from qodalis_cli_weather import (  # noqa: E402
    WEATHER_CONSOLE_PAGE,
    CliWeatherBuilder,
    PlaceNotFoundError,
    WeatherCache,
    fetch_weather_answer,
    map_current_weather,
    map_weather_forecast,
)
from qodalis_cli_weather.weather_data import (  # noqa: E402
    WeatherAnswer,
    js_number_string,
    parse_coordinates,
)
from tests.command_helpers import add_users, protect, run_command  # noqa: E402

API = "/api/v1/qcli/weather"

GEO: dict[str, Any] = {"results": [{
    "name": "Paris", "country": "France", "country_code": "FR", "admin1": "\u00cele-de-France Region",
    "latitude": 48.85341, "longitude": 2.3488,
}]}

WX: dict[str, Any] = {
    "utc_offset_seconds": 3600,
    "current": {
        "time": "2026-12-03T11:15", "temperature_2m": 12.4, "apparent_temperature": 9.5, "relative_humidity_2m": 71,
        "weather_code": 2, "wind_speed_10m": 13.5, "wind_direction_10m": 250, "pressure_msl": 1016.2,
        "visibility": 10040,
    },
    "daily": {
        "time": ["2026-12-03", "2026-12-04", "2026-12-05"],
        "weather_code": [61, 0, 3],
        "temperature_2m_max": [10.6, 9.4],
        "temperature_2m_min": [5.5, 4.6],
        "precipitation_probability_max": [80, 0],
    },
}

GEOCODER = "geocoding-api.open-meteo.com"


class FakeMeteo:
    """Open-Meteo: the geocoder answers ``geo``, the forecast ``body``; ``fail`` raises for every request."""

    def __init__(self, body: Any = None, geo: Any = None, fail: str | None = None) -> None:
        self.urls: list[str] = []
        self.body = copy.deepcopy(WX) if body is None else body
        self.geo = copy.deepcopy(GEO) if geo is None else geo
        self.fail = fail

    def __call__(self, url: str) -> Any:
        self.urls.append(url)
        if self.fail:
            raise RuntimeError(self.fail)
        return self.geo if urlparse(url).hostname == GEOCODER else self.body

    def places(self) -> list[str]:
        """The names the geocoder was asked for."""
        return [re.search(r"name=([^&]*)", u).group(1) for u in self.urls if GEOCODER in u]  # type: ignore[union-attr]


def forecast_url(lat: str, lon: str) -> str:
    return (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m,"
        "apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m,pressure_msl,"
        "visibility&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&timezone=auto&forecast_days=3&wind_speed_unit=kmh"
    )


def geocoding_url(name: str) -> str:
    return f"https://geocoding-api.open-meteo.com/v1/search?name={name}&count=10&language=en&format=json"


def _server(fetch: FakeMeteo, default: Any = "London", **kwargs: Any) -> Any:
    result = create_cli_server(CliServerOptions())
    builder = CliWeatherBuilder().set_fetch(fetch).set_default_location(default).set_console_dir(kwargs.pop("console", False))
    if "cache" in kwargs:
        builder.set_cache(kwargs.pop("cache"))
    if kwargs.pop("protected", False):
        protect(result)
    result.mount_plugin(builder.build())
    return result


# -- mapping ---------------------------------------------------------------------------------------------------

AT = datetime(2026, 12, 3, 10, 15, 0, 123000, tzinfo=timezone.utc)
ANSWER = WeatherAnswer("Paris", "France", WX, AT)


def _with_current(current: Any, offset: Any = 0) -> WeatherAnswer:
    return WeatherAnswer("Paris", "France", {**WX, "utc_offset_seconds": offset, "current": current}, AT)


def test_current_has_rounded_numbers_the_wmo_condition_the_compass_name_and_the_observation_time_in_utc():
    mapped = map_current_weather(ANSWER, "paris")
    assert list(mapped.items()) == [
        ("query", "paris"), ("location", "Paris, France"), ("condition", "Partly cloudy"), ("temperatureC", 12),
        ("feelsLikeC", 10), ("humidity", 71), ("windKmh", 14), ("windDirection", "WSW"), ("visibilityKm", 10),
        ("pressureHpa", 1016), ("observedAt", "2026-12-03T10:15:00Z"),
    ]


def test_rounding_is_half_away_from_zero_and_visibility_goes_to_one_decimal():
    c = map_current_weather(_with_current({
        "temperature_2m": -0.5, "apparent_temperature": 2.5, "wind_speed_10m": -2.5, "pressure_msl": 0.4,
        "visibility": 24140,
    }), "x")
    assert (c["temperatureC"], c["feelsLikeC"], c["windKmh"], c["pressureHpa"], c["visibilityKm"]) == (-1, 3, -3, 0, 24.1)
    zero = map_current_weather(_with_current({"temperature_2m": -0.4}), "x")["temperatureC"]
    assert zero == 0 and isinstance(zero, int) and str(zero) == "0"
    assert map_current_weather(_with_current({"visibility": 0}), "x")["visibilityKm"] == 0
    # a whole value is an int (it prints without .0), a rain chance is not rounded
    assert isinstance(map_current_weather(_with_current({"temperature_2m": 8.0}), "x")["temperatureC"], int)
    day = map_weather_forecast(WeatherAnswer("P", None, {"daily": {"time": ["d"], "precipitation_probability_max": [12.5]}}, AT), "x")
    assert day["days"][0]["rain"] == 12.5


def test_missing_or_non_numeric_values_are_null_and_an_unknown_weather_code_is_null():
    c = map_current_weather(_with_current({"temperature_2m": "x", "humidity": None, "weather_code": 4}), "x")
    assert {k: v for k, v in c.items() if k not in ("query", "location")} == {
        "condition": None, "temperatureC": None, "feelsLikeC": None, "humidity": None, "windKmh": None,
        "windDirection": None, "visibilityKm": None, "pressureHpa": None, "observedAt": None,
    }
    # a number sent as a string counts as missing, a boolean too
    assert map_current_weather(_with_current({"temperature_2m": "12", "humidity": True}), "x")["temperatureC"] is None
    for time in ("", "yesterday", "2026-13-03T11:15", "2026-12-03T25:15", "2026-12-03 11:15", "2026-02-30T11:15", None):
        assert map_current_weather(_with_current({"time": time}), "x")["observedAt"] is None, time


def test_a_missing_utc_offset_counts_as_zero():
    answer = WeatherAnswer("P", None, {"current": {"time": "2026-12-07T10:15"}, "daily": {"time": []}}, AT)
    assert map_current_weather(answer, "x")["observedAt"] == "2026-12-07T10:15:00Z"
    string_offset = _with_current({"time": "2026-12-07T10:15"}, "3600")
    assert map_current_weather(string_offset, "x")["observedAt"] == "2026-12-07T10:15:00Z"


def test_the_16_point_compass_is_round_of_degrees_over_22_5_mod_16():
    def direction(deg: float) -> Any:
        return map_current_weather(_with_current({"wind_direction_10m": deg}), "x")["windDirection"]

    degrees = [0, 11.24, 11.25, 22.5, 45, 90, 180, 270, 348.75, 349, 359, 360, 382.5]
    assert [direction(d) for d in degrees] == [
        "N", "N", "NNE", "NNE", "NE", "E", "S", "W", "N", "N", "N", "N", "NNE",
    ]
    assert direction(337.5) == "NNW" and direction(-22.5) == "NNW"


def test_observed_at_subtracts_the_utc_offset_also_negative_and_across_midnight():
    def at(time: str, offset: int) -> Any:
        return map_current_weather(_with_current({"time": time}, offset), "x")["observedAt"]

    assert at("2026-12-07T22:15", 32400) == "2026-12-07T13:15:00Z"
    assert at("2026-12-07T23:30", -10800) == "2026-12-08T02:30:00Z"
    assert at("2026-12-07T00:10", 3600) == "2026-12-06T23:10:00Z"


def test_location_is_name_country_or_the_name_alone():
    assert map_current_weather(WeatherAnswer("Oslo", None, WX, AT), "x")["location"] == "Oslo"


def test_forecast_has_the_wmo_condition_and_rounded_min_and_max_per_day_limited_to_days():
    mapped = map_weather_forecast(ANSWER, "paris")
    assert list(mapped) == ["query", "location", "days"]
    assert mapped["days"] == [
        {"date": "2026-12-03", "condition": "Light rain", "minC": 6, "maxC": 11, "rain": 80},
        {"date": "2026-12-04", "condition": "Clear", "minC": 5, "maxC": 9, "rain": 0},
        {"date": "2026-12-05", "condition": "Overcast", "minC": None, "maxC": None, "rain": None},
    ]
    assert list(mapped["days"][0]) == ["date", "condition", "minC", "maxC", "rain"]
    assert len(map_weather_forecast(ANSWER, "paris", 1)["days"]) == 1


def test_coordinates_are_written_like_javascript_prints_numbers():
    cases = [
        (51.5, "51.5"), (51.50, "51.5"), (2, "2"), (2.0, "2"), (-0.12, "-0.12"), (48.85341, "48.85341"),
        (-70.25, "-70.25"), (-0.0, "0"), (100.0, "100"), (0.000001, "0.000001"), (1e-7, "1e-7"),
        (1.5e21, "1.5e+21"), (1e21, "1e+21"), (123456789012345680000.0, "123456789012345680000"),
        (0.1 + 0.2, "0.30000000000000004"), (-33.5, "-33.5"), (180, "180"),
    ]
    for value, text in cases:
        assert js_number_string(value) == text, value


def test_the_commands_print_the_same_mapped_values_and_fetch_live():
    fetch = FakeMeteo()
    result = _server(fetch)
    with TestClient(result.app) as c:
        res = run_command(c, result, "weather forecast Paris", output_version=2)
        assert "3-day forecast for Paris, France" in res.text or "3-day forecast for Paris, France" in str(res.body)
        assert "Light rain" in str(res.body) and "2026-12-03" in str(res.body)
        run_command(c, result, "weather forecast Paris", output_version=2)
    assert len(fetch.urls) == 4  # geocoding and forecast each time, no cache


# -- lookup ----------------------------------------------------------------------------------------------------

PARIS_TEXAS = {"name": "Paris", "country": "United States", "country_code": "US", "admin1": "Texas",
               "latitude": 33.66094, "longitude": -95.55551}
PARIS_FRANCE = {"name": "Paris", "country": "France", "country_code": "FR", "admin1": "\u00cele-de-France Region",
                "latitude": 48.85341, "longitude": 2.3488}
TWO_PARIS = {"results": [PARIS_TEXAS, PARIS_FRANCE]}


def _lookup(place: str, geo: Any = TWO_PARIS) -> tuple[WeatherAnswer, list[str]]:
    fetch = FakeMeteo(geo=geo)
    return fetch_weather_answer(place, fetch), fetch.urls


def test_without_a_qualifier_the_first_result_is_used():
    answer, urls = _lookup("Paris")
    assert (answer.name, answer.country) == ("Paris", "United States")
    assert urls[1] == forecast_url("33.66094", "-95.55551")


def test_a_qualifier_matches_the_country_the_country_code_or_the_region_case_insensitively():
    for q in ("France", "france", "FR", "fr", "\u00cele-de-France Region"):
        answer, urls = _lookup(f"Paris, {q}")
        assert (answer.name, answer.country) == ("Paris", "France"), q
        assert urls[0] == geocoding_url("Paris")
    assert _lookup("Paris,Texas")[0].country == "United States"
    assert _lookup("  Paris  ,  fr ")[0].country == "France"


def test_a_qualifier_that_matches_nothing_falls_back_to_the_first_result_and_only_the_first_comma_splits():
    assert _lookup("Paris, Atlantis")[0].country == "United States"
    assert _lookup("Paris, France, Europe")[1][0] == geocoding_url("Paris")


def test_the_name_is_url_encoded_like_encode_uri_component():
    assert _lookup("Sao Paulo, Brazil")[1][0] == geocoding_url("Sao%20Paulo")
    assert _lookup("a&b=c/d")[1][0] == geocoding_url("a%26b%3Dc%2Fd")
    assert _lookup("It's (ok)! *~")[1][0] == geocoding_url("It's%20(ok)!%20*~")
    assert _lookup("M\u00fcnchen")[1][0] == geocoding_url("M%C3%BCnchen")


def test_a_place_of_two_decimal_numbers_is_not_geocoded_and_is_named_as_asked():
    answer, urls = _lookup(" 51.5 , -0.12 ")
    assert (answer.name, answer.country) == ("51.5 , -0.12", None)
    assert urls == [forecast_url("51.5", "-0.12")]
    assert map_current_weather(answer, "51.5 , -0.12")["location"] == "51.5 , -0.12"
    assert len(_lookup("90,180")[1]) == 1 and len(_lookup("-90,-180")[1]) == 1
    assert _lookup("35.0,139.00")[1] == [forecast_url("35", "139")]
    for odd in ("91,10", "10,181", "1,2,3", "a,b"):
        assert "geocoding" in _lookup(odd)[1][0], odd
    assert parse_coordinates("12.5,-3") == (12.5, -3.0) and parse_coordinates("12.,3") is None


def test_not_found_is_an_error_naming_the_place_as_asked():
    for geo in ({}, {"results": []}, {"results": [None, 5]}):
        with pytest.raises(PlaceNotFoundError, match="^place not found: Qzxqzx$"):
            _lookup("Qzxqzx", geo)
    with pytest.raises(PlaceNotFoundError, match="^place not found: Qzxqzx, Nowhere$"):
        _lookup("Qzxqzx, Nowhere", {"results": []})


def test_a_result_without_coordinates_and_an_answer_without_current_or_days_are_unusable():
    for hit in ({"name": "X"}, {"name": "X", "latitude": "1", "longitude": 2}):
        with pytest.raises(ValueError, match="unexpected answer from Open-Meteo"):
            _lookup("X", {"results": [hit]})
    for junk in ({"error": True, "reason": "Parameter latitude is invalid"}, {"current": {"time": "x"}}, {"daily": {"time": []}}, [], "x"):
        with pytest.raises(ValueError, match="unexpected answer from Open-Meteo"):
            fetch_weather_answer("Paris", FakeMeteo(body=junk))


def test_the_name_falls_back_to_the_asked_name_and_a_blank_country_is_none():
    answer, _ = _lookup("Nowhere ville", {"results": [{"name": " ", "country": "", "latitude": 1, "longitude": 2}]})
    assert (answer.name, answer.country) == ("Nowhere ville", None)


def test_the_cache_keeps_an_answer_ten_minutes_and_at_most_100_places_the_oldest_dropped():
    now = [0.0]
    cache = WeatherCache(clock=lambda: now[0])
    cache.set(" Paris ", ANSWER)
    now[0] = 599
    assert cache.get("paris") is ANSWER
    now[0] = 600
    assert cache.get("paris") is None and len(cache) == 0
    for i in range(101):
        cache.set(f"place {i}", ANSWER)
    assert len(cache) == 100 and cache.get("place 0") is None and cache.get("place 100") is ANSWER


# -- routes ----------------------------------------------------------------------------------------------------


def test_current_200_for_the_place_asked_for():
    fetch = FakeMeteo()
    with TestClient(_server(fetch).app) as c:
        res = c.get(f"{API}/current", params={"location": "  paris "})
        assert res.status_code == 200
        body = res.json()
        assert body["query"] == "paris" and body["location"] == "Paris, France" and body["condition"] == "Partly cloudy"
        assert body["temperatureC"] == 12 and body["windDirection"] == "WSW"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["observedAt"])
        assert list(body) == list(map_current_weather(ANSWER, "paris"))
    assert fetch.urls == [geocoding_url("paris"), forecast_url("48.85341", "2.3488")]


def test_forecast_is_three_days_by_default_and_days_one_to_three():
    fetch = FakeMeteo()
    with TestClient(_server(fetch).app) as c:
        everything = c.get(f"{API}/forecast", params={"location": "paris"}).json()
        assert len(everything["days"]) == 3
        assert everything["days"][0] == {"date": "2026-12-03", "condition": "Light rain", "minC": 6, "maxC": 11, "rain": 80}
        assert everything["days"][2] == {"date": "2026-12-05", "condition": "Overcast", "minC": None, "maxC": None, "rain": None}
        two = c.get(f"{API}/forecast", params={"location": "Rome", "days": "2"}).json()
        assert two["query"] == "Rome" and [d["date"] for d in two["days"]] == ["2026-12-03", "2026-12-04"]


def test_without_a_location_the_default_place_is_asked_read_every_time():
    fetch = FakeMeteo()
    place = ["Berlin"]
    with TestClient(_server(fetch, default=lambda: place[0]).app) as c:
        assert c.get(f"{API}/current").json()["query"] == "Berlin"
        place[0] = "New York"
        assert c.get(f"{API}/forecast", params={"location": "  "}).json()["query"] == "New York"
        place[0] = ""
        assert c.get(f"{API}/current").json()["query"] == "London"
    assert fetch.places() == ["Berlin", "New%20York", "London"]


def test_bad_requests_are_400_without_asking_open_meteo():
    fetch = FakeMeteo()
    with TestClient(_server(fetch).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}", params={"location": "x" * 101})
            assert (res.status_code, res.json()) == (400, {"error": "location is too long (100 characters at most)"})
        assert c.get(f"{API}/current", params={"location": "x" * 100}).status_code == 200
        assert len(c.get(f"{API}/forecast", params={"days": " 2 "}).json()["days"]) == 2
        for days in ("0", "4", "1.5", "two", "-1", "+2", "", " ", ["1", "2"]):
            res = c.get(f"{API}/forecast", params={"days": days})
            assert (res.status_code, res.json()) == (400, {"error": "days must be a number from 1 to 3"}), days
        assert c.get(f"{API}/current", params={"location": ["Rome", "Oslo"]}).json()["query"] == "London"
    assert fetch.places() == ["x" * 100, "London"]  # the second London is cached


def test_a_failed_or_unusable_answer_is_502_and_failures_are_not_cached():
    down = FakeMeteo(fail="HTTP 503: Service Unavailable")
    with TestClient(_server(down).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}", params={"location": "Paris"})
            assert (res.status_code, res.json()) == (
                502, {"error": "failed to fetch weather data: HTTP 503: Service Unavailable"},
            )
    assert len(down.urls) == 2
    for junk in ({"error": True, "reason": "Parameter latitude is invalid"}, {"current": {"time": "x"}}, {"daily": {"time": []}}):
        with TestClient(_server(FakeMeteo(body=junk)).app) as c:
            res = c.get(f"{API}/forecast", params={"location": "nowhere"})
            assert (res.status_code, res.json()) == (
                502, {"error": "failed to fetch weather data: unexpected answer from Open-Meteo"},
            )


def test_a_place_the_geocoder_does_not_know_is_404_not_requested_further_and_not_cached():
    for geo in ({"generationtime_ms": 0.1}, {"results": []}):
        fetch = FakeMeteo(geo=geo)
        with TestClient(_server(fetch).app) as c:
            for route in ("current", "forecast"):
                res = c.get(f"{API}/{route}", params={"location": " Qzxqzx "})
                assert (res.status_code, res.json()) == (404, {"error": "place not found: Qzxqzx"})
        assert fetch.urls == [geocoding_url("Qzxqzx")] * 2


async def test_concurrent_requests_for_a_place_share_one_lookup():
    import asyncio
    import threading

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    gate = threading.Event()
    fetch = FakeMeteo()

    def slow(url: str) -> Any:
        gate.wait(5)
        return fetch(url)

    plugin = CliWeatherBuilder().set_fetch(slow).set_console_dir(False).build()
    app = FastAPI()
    app.include_router(plugin.router, prefix=API)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        requests = [asyncio.ensure_future(c.get(f"{API}/{r}", params={"location": "Paris"})) for r in ("current", "forecast")]
        await asyncio.sleep(0.1)
        gate.set()
        answers = await asyncio.gather(*requests)
    assert [a.status_code for a in answers] == [200, 200]
    assert len(fetch.urls) == 2


def test_one_lookup_serves_both_routes_per_place_until_it_expires():
    fetch = FakeMeteo()
    now = [0.0]
    server = _server(fetch, cache=WeatherCache(clock=lambda: now[0]))
    # the answers are kept in the server's cache (the namespace weather): its clock is the one to move
    clock = lambda: 1_000_000 + now[0] * 1000  # noqa: E731
    server.cache._now = clock
    server.cache.store._now = clock
    with TestClient(server.app) as c:
        first = c.get(f"{API}/current", params={"location": "Paris"}).json()
        again = c.get(f"{API}/current", params={"location": " paris "}).json()
        assert again["query"] == "paris" and again["observedAt"] == first["observedAt"]
        assert c.get(f"{API}/forecast", params={"location": "PARIS", "days": "1"}).status_code == 200
        assert len(fetch.urls) == 2
        now[0] = 601
        c.get(f"{API}/forecast", params={"location": "paris"})
    assert len(fetch.urls) == 4


def test_on_a_protected_server_the_routes_need_a_signed_in_caller_and_no_permission():
    with TestClient(_server(FakeMeteo(), protected=True).app) as c:
        assert c.get(f"{API}/current").status_code == 401
        assert c.get(f"{API}/forecast").status_code == 401
        tokens = add_users(c, {"plain": []})
        headers = {"Authorization": f"Bearer {tokens['plain']}"}
        assert c.get(f"{API}/current", headers=headers).status_code == 200
        assert c.get(f"{API}/forecast", headers=headers).status_code == 200


# -- the Console page ------------------------------------------------------------------------------------------


def test_the_page_is_absent_without_a_build(tmp_path):
    result = _server(FakeMeteo(), console=str(tmp_path / "missing"))
    assert [e.id for e in result.builder.console_extensions] == []
    assert CliWeatherBuilder().set_console_dir(False).build().console_pages == []
    with TestClient(result.app) as c:
        assert c.get("/qcli/modules/weather/extension.js").status_code == 404


def test_the_page_is_registered_and_served_from_a_build(tmp_path):
    (tmp_path / "extension.js").write_text("export default {};")
    (tmp_path / "extension.css").write_text(".w{}")
    result = _server(FakeMeteo(), console=str(tmp_path), protected=True)
    [ext] = [e for e in result.builder.console_extensions if e.id == "weather"]
    assert (ext.title, ext.icon, ext.group, ext.order, ext.permission, ext.widgets) == (
        "Weather", "🌤️", "data", 30, None, ("overview",),
    )
    assert ext.titles == WEATHER_CONSOLE_PAGE["titles"] and len(ext.titles) == 10 and ext.titles["ro"] == "Vremea"
    assert re.fullmatch(r"/qcli/modules/weather/extension\.js\?v=[0-9a-f]{12}", ext.entry)
    assert re.fullmatch(r"/qcli/modules/weather/extension\.css\?v=[0-9a-f]{12}", ext.styles[0])
    with TestClient(result.app) as c:
        res = c.get("/qcli/modules/weather/extension.js")
        assert (res.status_code, res.text) == (200, "export default {};")
        assert c.get(f"{API}/current").status_code == 401


# -- the plugin's entry (installed from the plugin store, or added in code) -------------------------------------


def test_the_entry_mounts_the_routes_with_the_default_location_setting(tmp_path, monkeypatch):
    from qodalis_cli_weather import plugin as weather
    from qodalis_cli_weather import weather_builder

    fetch = FakeMeteo()
    monkeypatch.setattr(weather_builder, "fetch_json", fetch)
    result = create_cli_server(CliServerOptions(
        data_dir=str(tmp_path / "data"), configure=lambda b: b.add_plugin(weather, {"defaultLocation": "Paris"}),
    ))
    with TestClient(result.app) as c:
        assert c.get(f"{API}/current").json()["query"] == "Paris"
        copied = os.path.isfile(os.path.join(os.path.dirname(weather_builder.__file__), "console", "extension.js"))
        assert c.get("/qcli/modules/weather/extension.js").status_code == (200 if copied else 404)
    assert fetch.places() == ["Paris"]


def test_a_repeated_location_counts_as_none_on_both_routes_like_node():
    fetch = FakeMeteo()
    with TestClient(_server(fetch).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}?location=Paris&location=London")
            assert res.status_code == 200 and res.json()["query"] == "London"  # the default place
        long = "x" * 101
        assert c.get(f"{API}/current?location={long}&location=Rome").json()["query"] == "London"
    assert fetch.places() == ["London"]


async def _text_command(fetch: Any, line: str) -> tuple[Any, str]:
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(CliWeatherBuilder().set_fetch(fetch).set_console_dir(False).build())
    with TestClient(result.app) as c:
        res = run_command(c, result, line)
        return res.exit_code, res.plain


@pytest.mark.parametrize("sub,what", [("current", "weather"), ("forecast", "forecast")])
async def test_the_text_commands_catch_every_failure_and_print_like_node(sub, what):
    import json

    def bad_json(_url: str) -> Any:
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    cases = [
        (FakeMeteo(body={"error": True}), "unexpected answer from Open-Meteo"),
        (FakeMeteo(body=[]), "unexpected answer from Open-Meteo"),
        (FakeMeteo(geo={"results": [{"name": "x"}]}), "unexpected answer from Open-Meteo"),
        (bad_json, "Expecting value: line 1 column 1 (char 0)"),
        (FakeMeteo(fail="HTTP 503: Service Unavailable"), "HTTP 503: Service Unavailable"),
        (FakeMeteo(geo={}), "place not found: Paris"),
    ]
    for fetch, message in cases:
        code, plain = await _text_command(fetch, f"weather {sub} Paris")
        assert code == 1, message
        assert plain.endswith(f"Error: failed to fetch {what} data: {message}"), (plain, message)


def test_days_with_thousands_of_digits_is_400_not_a_500_and_leading_zeros_count_like_number():
    with TestClient(_server(FakeMeteo()).app) as c:
        for days in ("9" * 5000, "1" + "0" * 4400, "0" * 5000):
            res = c.get(f"{API}/forecast", params={"days": days})
            assert (res.status_code, res.json()) == (400, {"error": "days must be a number from 1 to 3"})
        assert len(c.get(f"{API}/forecast", params={"days": "0" * 5000 + "2"}).json()["days"]) == 2


def test_location_length_counts_utf16_code_units_like_javascript():
    with TestClient(_server(FakeMeteo()).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}", params={"location": "\U0001F30D" * 60})  # 120 code units
            assert (res.status_code, res.json()) == (400, {"error": "location is too long (100 characters at most)"})
        assert c.get(f"{API}/current", params={"location": "\U0001F30D" * 50}).status_code == 200  # exactly 100


def test_a_mapping_failure_is_502_like_a_fetch_failure(monkeypatch):
    from qodalis_cli_weather import weather_api

    def boom(*_a: Any, **_k: Any) -> Any:
        raise OverflowError("date value out of range")

    monkeypatch.setattr(weather_api, "map_current_weather", boom)
    monkeypatch.setattr(weather_api, "map_weather_forecast", boom)
    with TestClient(_server(FakeMeteo()).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}", params={"location": "Paris"})
            assert (res.status_code, res.json()) == (
                502, {"error": "failed to fetch weather data: date value out of range"},
            )
