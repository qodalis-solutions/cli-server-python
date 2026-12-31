"""The weather plugin's block pack for the site builder (``weather:forecast``) and the anonymous route it reads (``GET /api/qd/weather/public/forecast``; Node:
``weather-block.test.ts``).  Open-Meteo is never called: the fetch is a fake."""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_weather import QdWeatherBuilder, WeatherCache, make_answer_lookup
from qodalis_server_weather.weather_public import address_key, create_minute_limiter, create_weather_public_router, normal_city, valid_city, _to_f

from .command_helpers import protect
from .site_helpers import Api, Harness, start_site
from .test_site_block_packs import ok_publish, script_srcs
from .test_weather_api import FakeMeteo

PUBLIC = "/api/qd/weather/public/forecast"
WX_THREE = {
    "utc_offset_seconds": 3600,
    "current": {"time": "2026-12-03T11:15", "temperature_2m": 12.4},
    "daily": {"time": ["2026-12-03", "2026-12-04", "2026-12-05"], "weather_code": [61, 0, 3], "temperature_2m_max": [10, 20, 30], "temperature_2m_min": [0, 5, 10],
              "precipitation_probability_max": [80, 0, 10]},
}


class Server:
    def __init__(self, h: Harness, weather: Any, a: Api) -> None:
        self.h, self.weather, self.a = h, weather, a

    def get(self, query: str, **kw: Any) -> Any:
        return self.h.client.get(f"{PUBLIC}?{query}", **kw)


@pytest.fixture
def start() -> Iterator[Any]:
    made: list[Harness] = []

    def make(fetch: FakeMeteo, mount: bool = True) -> Server:
        h = start_site("memory")
        made.append(h)
        weather = QdWeatherBuilder().set_fetch(fetch).set_console_dir(False).build()
        if mount:
            h.cli.mount_plugin(weather)
        return Server(h, weather, Api(h))

    yield make
    for h in made:
        h.dispose()


def meteo(**kw: Any) -> FakeMeteo:
    return FakeMeteo(body=kw.pop("body", WX_THREE), **kw)


# ---------------------------------------------------------------------------------------------------------------- the public route


def test_it_answers_without_credentials_in_metric_or_imperial_with_a_short_cache_and_no_cors_header_a_place_is_looked_up_once_whatever_its_spelling(start):
    fake = meteo()
    s = start(fake)
    res = s.get("city=Paris")
    assert res.status_code == 200
    assert "access-control-allow-origin" not in res.headers
    assert (res.headers["cache-control"], res.headers["x-content-type-options"], res.headers["vary"]) == ("public, max-age=300", "nosniff", "Origin")
    body = res.json()
    assert (body["location"], body["units"]) == ("Paris, France", "metric")
    assert [(d["date"], d["min"], d["max"], d["rain"]) for d in body["days"]] == [("2026-12-03", 0, 10, 80), ("2026-12-04", 5, 20, 0), ("2026-12-05", 10, 30, 10)]
    assert set(body["days"][0]) == {"date", "condition", "min", "max", "rain"}
    imperial = s.get("city=%20PARIS%20&units=imperial")
    assert [[d["min"], d["max"]] for d in imperial.json()["days"]] == [[32, 50], [41, 68], [50, 86]]
    assert s.get("city=pa%20%20ris").status_code == 200
    assert [p.replace("%20", " ") for p in fake.places()] == ["Paris", "pa ris"]


def test_only_the_origin_of_a_site_on_its_own_host_name_gets_a_cors_header_exactly_that_origin(start):
    s = start(meteo())
    site = s.a.site(pathPrefix="", hosts=["www.example.test"])
    ok_publish(s.a, site["id"], [site["homePageId"]])
    allowed = s.get("city=Paris", headers={"Origin": "https://www.example.test"})
    assert allowed.headers["access-control-allow-origin"] == "https://www.example.test"
    assert "access-control-allow-origin" not in s.get("city=Paris", headers={"Origin": "https://evil.example"}).headers
    assert "access-control-allow-origin" not in s.get("city=Paris", headers={"Origin": "null"}).headers
    assert "access-control-allow-origin" not in s.get("city=Paris").headers
    # an error answer is read by the same page: it carries the header too
    assert s.get("city=", headers={"Origin": "https://www.example.test"}).headers["access-control-allow-origin"] == "https://www.example.test"


def test_a_missing_long_or_odd_city_other_units_and_a_repeated_parameter_are_400(start):
    s = start(meteo())
    for query in ("", "city=", "city=%20%20", "city=" + "x" * 101, "city=Paris;DROP", "city=12345", "city=Pa1ris", "city=Paris&units=kelvin", "city=a&city=b", "city=Paris&units=a&units=b",
                  "city=%00Paris", "city=-Paris"):
        res = s.get(query)
        assert (query, res.status_code, res.headers["cache-control"]) == (query, 400, "no-store")
    assert s.get("city=" + "x" * 100).status_code == 200
    assert s.get("city=" + "%F0%9F%98%80" * 3).status_code == 400
    assert s.get("city=Paris%0A").status_code == 200  # the ends are trimmed
    from urllib.parse import quote

    assert s.get("city=" + quote("Saint-\u00c9tienne, d'Or")).status_code == 200
    assert s.get("city=" + quote("St. John\u2019s")).status_code == 200
    assert s.get("city=" + quote("\u6771\u4eac")).status_code == 200
    assert s.get("city=Paris&units=").json()["units"] == "metric"


def test_an_unknown_place_is_404_and_remembered_an_upstream_failure_is_502_without_its_text_and_not_remembered(start):
    nowhere = meteo(geo={})
    s = start(nowhere)
    first = s.get("city=Nowhereville")
    assert (first.status_code, first.json(), first.headers["cache-control"]) == (404, {"error": "place not found"}, "public, max-age=300")
    assert s.get("city=nowhereville").status_code == 404
    assert len(nowhere.urls) == 1
    broken = start(meteo(fail="upstream secret detail"))
    res = broken.get("city=Paris")
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (502, {"error": "the forecast is not available now"}, "no-store")
    assert "secret" not in res.text
    assert broken.get("city=Paris").status_code == 502


def test_it_is_limited_per_address_the_sixty_first_request_is_429(start):
    s = start(meteo())
    statuses = [s.get("city=Paris").status_code for _ in range(61)]
    assert statuses[:60] == [200] * 60 and statuses[60] == 429
    limited = s.get("city=Paris")
    assert (limited.json(), limited.headers["cache-control"]) == ({"error": "too many requests"}, "no-store")


def test_everybody_together_is_held_to_the_upstream_cap_a_new_city_past_it_is_503_a_known_one_is_still_answered_and_a_minute_later_it_works():
    clock = [0.0]
    cache = WeatherCache()
    app = FastAPI()
    app.include_router(create_weather_public_router(make_answer_lookup(meteo(), cache), upstream_per_minute=2, now=lambda: clock[0], limit_per_minute=1000))
    with TestClient(app) as client:
        get = lambda city: client.get(f"/forecast?city={city}").status_code  # noqa: E731
        assert [get("Paris"), get("Berlin"), get("Madrid"), get("Paris")] == [200, 200, 503, 200]
        clock[0] = 61.0
        assert get("Madrid") == 200
        # an answer kept past its life is served when the cap is reached (an older answer is better than none)
        clock[0] = 61.0 + 11 * 60
        assert [get("Paris"), get("Berlin"), get("Oslo")] == [200, 200, 503]


def test_the_limiter_counts_a_sliding_minute_and_is_capped():
    t = [0.0]
    allowed = create_minute_limiter(2, lambda: t[0])
    assert [allowed("a"), allowed("a"), allowed("a")] == [True, True, False]
    t[0] = 61.0
    assert allowed("a") is True
    many = create_minute_limiter(1, lambda: t[0])
    assert all(many(f"k{i}") for i in range(5100))
    assert many("k0") is True  # the oldest keys were forgotten


def test_the_address_a_limit_counts_is_the_shared_key_an_ipv6_address_by_its_56_and_a_mapped_one_as_ipv4():
    from qodalis_server_abstractions import ip_key

    assert address_key("203.0.113.9") == "203.0.113.9"
    assert address_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert address_key("2001:db8:1:2:3:4:5:6") == address_key("2001:db8:1:2:ffff::1") == ip_key("2001:db8:1:2:3:4:5:6")
    assert address_key("2001:db8:1:2:3:4:5:6") != address_key("2001:db8:1:200::1")
    assert address_key(None) == "unknown" and address_key("") == "unknown"
    # one helper for every plugin that limits public requests
    from qodalis_server_site.actions import ip_key as site_ip_key

    assert site_ip_key is ip_key


def test_a_switched_off_pack_s_forecast_route_answers_404_switched_on_again_it_answers_200(start):
    s = start(meteo())
    assert s.get("city=Paris").status_code == 200
    assert s.a.put("/block-packs/weather/disabled", {"disabled": True}).json()["disabled"] is True
    off = s.get("city=Paris")
    assert (off.status_code, off.json()) == (404, {"error": "not found"})
    assert s.a.put("/block-packs/weather/disabled", {"disabled": False}).json()["disabled"] is False
    assert s.get("city=Paris").status_code == 200


def test_the_limit_counts_the_address_the_server_resolves_behind_a_trusted_proxy_not_the_proxy(start):
    from qodalis_server import QdShellOptions

    h = start_site("memory", server={"shell": QdShellOptions(trust_proxy=True)})
    try:
        weather = QdWeatherBuilder().set_fetch(meteo()).set_console_dir(False).build()
        h.cli.mount_plugin(weather)

        def ask(address: str) -> int:
            return h.client.get(f"{PUBLIC}?city=Paris", headers={"X-Forwarded-For": address}).status_code

        assert [ask("203.0.113.7") for _ in range(61)][-2:] == [200, 429]
        # another visitor behind the same proxy has a bucket of their own (without the setting they would all share the proxy's)
        assert ask("203.0.113.8") == 200
        # an IPv6 visitor counts by the /56: another /64 of the same /56 shares the bucket
        assert [ask("2001:db8:1:2::1") for _ in range(60)][-1] == 200
        assert ask("2001:db8:1:3::9") == 429
        assert ask("2001:db8:1:100::1") == 200
    finally:
        h.dispose()


def test_without_the_trust_proxy_setting_the_forwarded_header_changes_nothing_everybody_shares_the_peer(start):
    s = start(meteo())
    assert [s.h.client.get(f"{PUBLIC}?city=Paris", headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code for i in range(61)][-2:] == [200, 429]


def test_the_city_rules_and_the_fahrenheit_rounding_are_javascripts():
    assert [valid_city(c) for c in ("Paris", "Saint-\u00c9tienne", "\u00c9", "a b", "St. John's", "x\u0301", "\u0301x", "", "1x", "x1", "a_b", "a\tb", "a\nb", "\u4e2d\u6587")] == [
        True, True, True, True, True, True, True, False, False, False, False, False, False, True]
    assert normal_city("  Pa   RIS ") == "pa ris"
    assert [_to_f(c) for c in (0, 10, -40, 36.6, -0.3, 0.05, None)] == [32, 50, -40, 98, 31, 32, None]


def test_the_route_answers_only_while_the_pack_is_registered_a_server_without_the_site_plugin_has_no_such_route():
    bare = create_qd_server(QdServerOptions())
    bare.mount_plugin(QdWeatherBuilder().set_fetch(meteo()).set_console_dir(False).build())
    with TestClient(bare.app) as client:
        res = client.get(f"{PUBLIC}?city=Paris")
        assert (res.status_code, res.json()) == (404, {"error": "not found"})
        assert client.get("/api/v1/qd/weather/current?location=Paris").status_code == 200


def test_the_route_is_open_on_a_server_that_protects_its_api_and_the_api_is_not(start):
    h = start_site("memory")
    protect(h.cli)
    weather = QdWeatherBuilder().set_fetch(meteo()).set_console_dir(False).build()
    h.cli.mount_plugin(weather)
    try:
        assert h.client.get(f"{PUBLIC}?city=Paris").status_code == 200
        assert h.client.get("/api/v1/qd/weather/current?location=Paris").status_code == 401
        assert f"{PUBLIC.rsplit('/', 1)[0]}/*" in h.cli.public_qd_routes
    finally:
        h.dispose()


# ---------------------------------------------------------------------------------------------------------------- the block pack


def test_the_pack_is_registered_when_the_site_plugin_is_there_unregistered_when_the_plugin_stops_and_the_plugin_still_works_without_it(start):
    s = start(meteo())
    pack = s.a.get("/block-packs/weather").json()
    assert (pack["id"], pack["scripts"], pack["publicRoutes"], pack["plugin"], pack["disabled"]) == ("weather", True, ["/api/qd/weather/public/"], "weather", False)
    assert pack["blocks"] == [{"type": "weather:forecast", "name": "Weather forecast", "description": "The forecast of the next days for a city (the weather plugin)", "needsStorage": False}]
    assert s.h.plugin.service.blocks.has("weather") is True
    s.weather.dispose()
    assert s.h.plugin.service.blocks.has("weather") is False
    assert s.get("city=Paris").status_code == 404
    bare = create_qd_server(QdServerOptions())
    bare.mount_plugin(QdWeatherBuilder().set_console_dir(False).build())  # no site plugin: nothing raises


def test_a_page_with_the_block_the_template_has_the_city_and_units_the_script_is_served_and_allowed_with_the_public_route_and_it_only_reads_text(start):
    s = start(meteo())
    site = s.a.site(pathPrefix="/p")
    page = s.a.page(site["id"], title="Visit", path="/visit")
    current = s.a.get(f"/pages/{page['id']}").json()
    put = s.a.put(f"/pages/{page['id']}", {"revision": current["revision"], "document": {"version": 1, "blocks": [
        {"id": "w", "type": "weather:forecast", "settings": {"city": 'Paris "<b>"', "units": "imperial"}}]}})
    assert put.status_code == 200, put.text
    ok_publish(s.a, site["id"], [site["homePageId"], page["id"]])
    res = s.h.client.get("/p/visit")
    assert 'data-units="imperial"' in res.text or "weather-forecast" in res.text
    assert 'class="weather-forecast"' in res.text
    script = next(x for x in script_srcs(res.text) if re.search(r"pack\.weather\.", x))
    policy = res.headers["content-security-policy"]
    assert script in policy and "sandbox" not in policy
    assert re.search(r"connect-src [^;]*/api/qd/weather/public/", policy)
    js = s.h.client.get(script)
    assert js.status_code == 200
    assert "/api/qd/weather/public/forecast" in js.text
    assert not re.search(r"innerHTML|insertAdjacentHTML|eval\(", js.text)
    assert "Intl.DateTimeFormat" in js.text and "The forecast is not available right now." in js.text and "is-loading" in js.text
    assert re.search(r"pack\.weather\.[0-9a-f]{20}\.css", res.text)
    catalog = next(b for b in s.a.get(f"/catalog?site={site['id']}").json()["blocks"] if b["type"] == "weather:forecast")
    assert catalog["pack"] == {"id": "weather", "name": "Weather"}
    assert [f["name"] for f in catalog["fields"]] == ["city", "units"]


def test_the_pack_is_the_same_bytes_as_the_node_plugins_script_with_the_route_filled_in():
    from qodalis_server_weather import weather_block_pack

    pack = weather_block_pack()
    script = next(f["content"] for f in pack["files"] if f["path"] == "js/weather.js")
    assert "var ROUTE = '/api/qd/weather/public/forecast';" in script and "__ROUTE__" not in script
    assert "'\\u00b0F'" in script and "\\d{4}" in script
    assert [f["path"] for f in pack["files"]] == ["blocks/forecast.html", "css/weather.css", "js/weather.js"]
    assert pack["publicRoutes"] == ["/api/qd/weather/public/"]
