"""The weather plugin's API (``/api/v1/qcli/weather``) and Console page: the one mapping of wttr.in's JSON (commands
and routes), the routes (default place, validation, 502, the cache), their protection on a protected server, and
the page (absent without a build, served from one).  No network: wttr.in is a fake fetch."""

from __future__ import annotations

import copy
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from qodalis_cli import CliServerOptions, create_cli_server  # noqa: E402
from qodalis_cli_weather import (  # noqa: E402
    WEATHER_CONSOLE_PAGE,
    CliWeatherBuilder,
    WeatherCache,
    map_weather,
)
from tests.command_helpers import add_users, protect, run_command  # noqa: E402

API = "/api/v1/qcli/weather"

WTTR: dict[str, Any] = {
    "nearest_area": [{"areaName": [{"value": "Paris"}], "country": [{"value": "France"}]}],
    "current_condition": [{
        "weatherDesc": [{"value": "Partly cloudy"}], "temp_C": "12", "FeelsLikeC": "10", "humidity": "71",
        "windspeedKmph": "14", "winddir16Point": "WSW", "visibility": "10", "pressure": "1016",
        "localObsDateTime": "2026-12-03 11:15 AM",
    }],
    "weather": [
        {"date": "2026-12-03", "mintempC": "6", "maxtempC": "11",
         "hourly": [{}] * 4 + [{"weatherDesc": [{"value": "Light rain"}], "chanceofrain": "80"}]},
        {"date": "2026-12-04", "mintempC": "5", "maxtempC": "9.5",
         "hourly": [{}] * 4 + [{"weatherDesc": [{"value": "Sunny"}], "chanceofrain": "0"}]},
        {"date": "2026-12-05", "mintempC": "x", "maxtempC": "8", "hourly": []},
    ],
}


class FakeWttr:
    """wttr.in: the places asked for; ``fail`` raises, ``answer`` replaces the JSON."""

    def __init__(self, answer: Any = None, fail: str | None = None) -> None:
        self.calls: list[str] = []
        self.answer = copy.deepcopy(WTTR) if answer is None else answer
        self.fail = fail

    def __call__(self, location: str) -> Any:
        self.calls.append(location)
        if self.fail:
            raise RuntimeError(self.fail)
        return self.answer


def _server(fetch: FakeWttr, default: Any = "London", **kwargs: Any) -> Any:
    result = create_cli_server(CliServerOptions())
    builder = CliWeatherBuilder().set_fetch(fetch).set_default_location(default).set_console_dir(kwargs.pop("console", False))
    if "cache" in kwargs:
        builder.set_cache(kwargs.pop("cache"))
    if kwargs.pop("protected", False):
        protect(result)
    result.mount_plugin(builder.build())
    return result


# -- mapping ---------------------------------------------------------------------------------------------------


def test_the_mapping_gives_the_contracts_objects_in_its_field_order():
    fetched = datetime(2026, 12, 3, 10, 15, 0, 123456, tzinfo=timezone.utc)
    mapped = map_weather(WTTR, "paris", fetched)
    assert list(mapped["current"].items()) == [
        ("query", "paris"), ("location", "Paris, France"), ("condition", "Partly cloudy"), ("temperatureC", 12),
        ("feelsLikeC", 10), ("humidity", 71), ("windKmh", 14), ("windDirection", "WSW"), ("visibilityKm", 10),
        ("pressureHpa", 1016), ("observedAt", "2026-12-03T10:15:00Z"),
    ]
    assert list(mapped["forecast"]) == ["query", "location", "days"]
    assert mapped["forecast"]["days"] == [
        {"date": "2026-12-03", "condition": "Light rain", "minC": 6, "maxC": 11, "rain": 80},
        {"date": "2026-12-04", "condition": "Sunny", "minC": 5, "maxC": 9.5, "rain": 0},
        {"date": "2026-12-05", "condition": None, "minC": None, "maxC": 8, "rain": None},
    ]
    assert list(mapped["forecast"]["days"][0]) == ["date", "condition", "minC", "maxC", "rain"]


def test_missing_values_are_null_and_an_unusable_answer_raises():
    answer = copy.deepcopy(WTTR)
    answer["current_condition"][0] = {"temp_C": "", "humidity": "NaN", "weatherDesc": [{"value": " "}],
                                      "localObsDateTime": "2026-02-30 11:15 AM"}
    answer["nearest_area"][0]["country"] = []
    answer["weather"] = [{"mintempC": "1"}]
    mapped = map_weather(answer, "x")
    current = mapped["current"]
    assert {k: current[k] for k in ("location", "condition", "temperatureC", "humidity", "windDirection", "observedAt")} == {
        "location": "Paris", "condition": None, "temperatureC": None, "humidity": None, "windDirection": None,
        "observedAt": None,
    }
    for text, parses in (("2026-12-03 1:05 pm", True), ("2026-12-03 13:05 PM", False), ("2026-12-03", False), (None, False)):
        answer["current_condition"][0]["localObsDateTime"] = text
        assert (map_weather(answer, "x")["current"]["observedAt"] is not None) is parses, text
    assert mapped["forecast"]["days"] == [{"date": "", "condition": None, "minC": 1, "maxC": None, "rain": None}]
    no_name = copy.deepcopy(WTTR)
    no_name["nearest_area"][0]["areaName"] = [{"value": ""}]
    for bad in ({}, {"nearest_area": []}, no_name, {**WTTR, "current_condition": []}, {**WTTR, "weather": None}, "text"):
        with pytest.raises(ValueError, match="unexpected answer from wttr.in"):
            map_weather(bad, "x")


def test_the_cache_expires_and_drops_the_oldest_place():
    now = [0.0]
    cache = WeatherCache(ttl=600, max_places=2, clock=lambda: now[0])
    at = datetime.now(timezone.utc)
    cache.set(" Paris ", {"a": 1}, at)
    assert cache.get("paris") == ({"a": 1}, at)
    cache.set("rome", {}, at)
    cache.set("oslo", {}, at)
    assert cache.get("paris") is None and len(cache) == 2
    now[0] = 600
    assert cache.get("rome") is None


# -- routes ----------------------------------------------------------------------------------------------------


def test_current_and_forecast():
    fetch = FakeWttr()
    with TestClient(_server(fetch).app) as c:
        res = c.get(f"{API}/current", params={"location": "paris"})
        assert res.status_code == 200
        body = res.json()
        assert body["query"] == "paris" and body["location"] == "Paris, France" and body["temperatureC"] == 12
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["observedAt"])
        assert list(body) == list(map_weather(WTTR, "paris")["current"])
        forecast = c.get(f"{API}/forecast", params={"location": "Rome", "days": "2"}).json()
        assert forecast["query"] == "Rome" and [d["date"] for d in forecast["days"]] == ["2026-12-03", "2026-12-04"]
        assert len(c.get(f"{API}/forecast", params={"location": "Rome"}).json()["days"]) == 3
    assert fetch.calls == ["paris", "Rome"]


def test_without_a_location_the_default_place_is_asked_read_every_time():
    fetch = FakeWttr()
    place = ["Berlin"]
    with TestClient(_server(fetch, default=lambda: place[0]).app) as c:
        assert c.get(f"{API}/current").json()["query"] == "Berlin"
        place[0] = "Oslo"
        assert c.get(f"{API}/forecast", params={"location": "  "}).json()["query"] == "Oslo"
        place[0] = ""
        assert c.get(f"{API}/current").json()["query"] == "London"
    assert fetch.calls == ["Berlin", "Oslo", "London"]


def test_bad_requests_are_400_without_asking_wttr():
    fetch = FakeWttr()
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
    assert fetch.calls == ["x" * 100, "London"]


def test_a_failed_or_unusable_answer_is_502():
    with TestClient(_server(FakeWttr(fail="HTTP 503: Service Unavailable")).app) as c:
        for route in ("current", "forecast"):
            res = c.get(f"{API}/{route}", params={"location": "Paris"})
            assert (res.status_code, res.json()) == (
                502, {"error": "failed to fetch weather data: HTTP 503: Service Unavailable"},
            )
    fetch = FakeWttr(answer={"nearest_area": []})
    with TestClient(_server(fetch).app) as c:
        res = c.get(f"{API}/current")
        assert (res.status_code, res.json()) == (502, {"error": "failed to fetch weather data: unexpected answer from wttr.in"})
        c.get(f"{API}/current")
    assert len(fetch.calls) == 2  # a failure is not cached


async def test_concurrent_requests_for_a_place_share_one_fetch():
    import threading

    from httpx import ASGITransport, AsyncClient

    gate = threading.Event()
    fetch = FakeWttr()

    def slow(location: str) -> Any:
        gate.wait(5)
        return fetch(location)

    plugin = CliWeatherBuilder().set_fetch(slow).set_console_dir(False).build()
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(plugin.router, prefix=API)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        import asyncio

        requests = [asyncio.ensure_future(c.get(f"{API}/{r}", params={"location": "Paris"})) for r in ("current", "forecast")]
        await asyncio.sleep(0.1)
        gate.set()
        answers = await asyncio.gather(*requests)
    assert [a.status_code for a in answers] == [200, 200]
    assert fetch.calls == ["Paris"]


def test_one_upstream_call_serves_both_routes_per_place_until_it_expires():
    fetch = FakeWttr()
    now = [0.0]
    with TestClient(_server(fetch, cache=WeatherCache(clock=lambda: now[0])).app) as c:
        first = c.get(f"{API}/current", params={"location": "Paris"}).json()
        again = c.get(f"{API}/current", params={"location": " paris "}).json()
        assert again["query"] == "paris" and again["observedAt"] == first["observedAt"]
        assert c.get(f"{API}/forecast", params={"location": "PARIS", "days": "1"}).status_code == 200
        assert fetch.calls == ["Paris"]
        now[0] = 601
        c.get(f"{API}/forecast", params={"location": "paris"})
    assert fetch.calls == ["Paris", "paris"]


def test_the_commands_use_the_same_fetch_and_mapping_live():
    fetch = FakeWttr()
    result = _server(fetch)
    with TestClient(result.app) as c:
        for _ in range(2):
            assert "Weather for Paris, France" in run_command(c, result, "weather current Paris").text
    assert fetch.calls == ["Paris", "Paris"]


def test_on_a_protected_server_the_routes_need_a_signed_in_caller_and_no_permission():
    with TestClient(_server(FakeWttr(), protected=True).app) as c:
        assert c.get(f"{API}/current").status_code == 401
        assert c.get(f"{API}/forecast").status_code == 401
        tokens = add_users(c, {"plain": []})
        headers = {"Authorization": f"Bearer {tokens['plain']}"}
        assert c.get(f"{API}/current", headers=headers).status_code == 200
        assert c.get(f"{API}/forecast", headers=headers).status_code == 200


# -- the Console page ------------------------------------------------------------------------------------------


def test_the_page_is_absent_without_a_build(tmp_path):
    result = _server(FakeWttr(), console=str(tmp_path / "missing"))
    assert [e.id for e in result.builder.console_extensions] == []
    assert CliWeatherBuilder().set_console_dir(False).build().console_pages == []
    with TestClient(result.app) as c:
        assert c.get("/qcli/modules/weather/extension.js").status_code == 404


def test_the_page_is_registered_and_served_from_a_build(tmp_path):
    (tmp_path / "extension.js").write_text("export default {};")
    (tmp_path / "extension.css").write_text(".w{}")
    result = _server(FakeWttr(), console=str(tmp_path), protected=True)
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

    fetch = FakeWttr()
    monkeypatch.setattr(weather_builder, "fetch_weather_data", fetch)
    result = create_cli_server(CliServerOptions(
        data_dir=str(tmp_path / "data"), configure=lambda b: b.add_plugin(weather, {"defaultLocation": "Paris"}),
    ))
    with TestClient(result.app) as c:
        assert c.get(f"{API}/current").json()["query"] == "Paris"
        copied = os.path.isfile(os.path.join(os.path.dirname(weather_builder.__file__), "console", "extension.js"))
        assert c.get("/qcli/modules/weather/extension.js").status_code == (200 if copied else 404)
    assert fetch.calls == ["Paris"]
