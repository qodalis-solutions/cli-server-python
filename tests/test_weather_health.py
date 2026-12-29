"""Open-Meteo is in the health list from the start (``weather``): unknown until a call was made, failing when it cannot be reached or answers 5xx (contract 37)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from .test_weather_api import API, FakeMeteo, _server


def _entry(result):
    return next((s for s in result.service_health.state() if s["id"] == "weather"), None)


def test_weather_is_unknown_at_start_ok_after_an_answer_failing_when_the_api_cannot_be_reached_or_answers_5xx_and_ok_again_after():
    fetch = FakeMeteo()
    result = _server(fetch)
    entry = _entry(result)
    assert (entry["name"], entry["description"], entry["state"]) == ("Weather", "Open-Meteo", "unknown")
    with TestClient(result.app) as client:
        client.get(f"{API}/current?location=paris")
        assert _entry(result)["state"] == "ok"
        fetch.fail = "getaddrinfo ENOTFOUND api.open-meteo.com"
        client.get(f"{API}/current?location=lyon")
        assert _entry(result)["state"] == "failing"
        assert "service:weather" in [i["id"] for i in asyncio.run(result.attention.get())["items"]]
        fetch.fail = "HTTP 503: Service Unavailable"
        client.get(f"{API}/current?location=nice")
        assert _entry(result)["state"] == "failing"
        fetch.fail = None
        client.get(f"{API}/current?location=paris2")
        assert _entry(result)["state"] == "ok"


def test_a_refusal_about_the_request_and_an_unknown_place_are_not_a_failure():
    fetch = FakeMeteo(geo={"results": []})
    result = _server(fetch)
    with TestClient(result.app) as client:
        assert client.get(f"{API}/current?location=nowhere").status_code == 404
        assert _entry(result)["state"] == "ok"
        fetch.fail = "HTTP 429: Too Many Requests"
        client.get(f"{API}/current?location=other")
        assert _entry(result)["state"] == "ok"


def test_the_entry_leaves_the_list_when_the_plugin_stops():
    from qodalis_server import create_qd_server
    from qodalis_server_weather import QdWeatherBuilder

    result = create_qd_server()
    plugin = QdWeatherBuilder().set_fetch(FakeMeteo()).set_console_dir(False).build()
    result.mount_plugin(plugin)
    assert _entry(result) is not None
    plugin.dispose()
    assert _entry(result) is None
