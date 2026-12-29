"""Output v2 of the demo processors (echo, hash, base64, hello, time, math, status, system), the weather plugin
and the ``http`` parent: the blocks, the plain text, errors with exit code 1."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server.abstractions import CliProcessCommand
from qodalis_server.processors.cli_http_command_processor import CliHttpCommandProcessor
from qodalis_server_abstractions import CliCollectingOutput, render_plain_text
from qodalis_server_weather import weather_module
from qodalis_server_weather.weather_module import WeatherModule

from .demo_processors import (
    CliBase64CommandProcessor,
    CliEchoCommandProcessor,
    CliHashCommandProcessor,
    CliStatusCommandProcessor,
    CliSystemCommandProcessor,
)
from processors import CliHelloCommandProcessor, CliMathCommandProcessor, CliTimeCommandProcessor  # noqa: E402


async def _run(processor: Any, value: str | None = None, version: int = 2, **args: Any) -> tuple[int, list[dict]]:
    # A quoted value is split by the server (get_positional_text); a plain one as the terminal sends it
    positionals = value.split() if value and '"' not in value else None
    command = CliProcessCommand(
        command=processor.command, raw_command=f"{processor.command} {value or ''}", value=value, args=args,
        **({"positionals": positionals} if positionals is not None else {}),
    )
    out = CliCollectingOutput(version=version)
    code = await processor.handle_output(command, out)
    return (0 if code is None else code), out.blocks


def _sub(processor: Any, name: str) -> Any:
    return next(p for p in processor.processors if p.command == name)


def _error(blocks: list[dict], text: str) -> None:
    assert blocks == [{"type": "text", "value": text, "style": "error"}]


# -- one-value commands ------------------------------------------------------


@pytest.mark.asyncio
async def test_echo_writes_one_plain_text():
    assert await _run(CliEchoCommandProcessor(), '"a  b" c') == (0, [{"type": "text", "value": "a  b c"}])
    assert await _run(CliEchoCommandProcessor()) == (0, [{"type": "text", "value": ""}])


@pytest.mark.asyncio
async def test_hash_digest_and_errors():
    assert await _run(CliHashCommandProcessor(), "abc", algorithm="MD5") == (
        0, [{"type": "text", "value": "md5: 900150983cd24fb0d6963f7d28e17f72"}],
    )
    code, blocks = await _run(CliHashCommandProcessor(), "abc")
    assert code == 0 and blocks[0]["value"].startswith("sha256: ba7816bf")
    code, blocks = await _run(CliHashCommandProcessor())
    assert code == 1
    _error(blocks, "Error: usage: hash <text> [--algorithm sha256]")
    code, blocks = await _run(CliHashCommandProcessor(), "abc", algorithm="crc")
    assert code == 1
    _error(blocks, "Error: unsupported algorithm: crc. Supported: md5, sha1, sha256, sha512")


@pytest.mark.asyncio
async def test_base64_encode_decode_and_errors():
    b64 = CliBase64CommandProcessor()
    assert await _run(_sub(b64, "encode"), "hello") == (0, [{"type": "text", "value": "aGVsbG8="}])
    assert await _run(_sub(b64, "decode"), "aGVsbG8=") == (0, [{"type": "text", "value": "hello"}])
    for processor, text in [
        (b64, "Error: usage: base64 encode|decode <text>"),
        (_sub(b64, "encode"), "Error: usage: base64 encode <text>"),
        (_sub(b64, "decode"), "Error: usage: base64 decode <base64string>"),
    ]:
        code, blocks = await _run(processor)
        assert code == 1
        _error(blocks, text)
    code, blocks = await _run(_sub(b64, "decode"), "a")
    assert code == 1
    _error(blocks, "Error: Invalid Base64 input")


@pytest.mark.asyncio
async def test_hello_name_flag_positional_or_world():
    assert (await _run(CliHelloCommandProcessor(), name="Ana"))[1] == [{"type": "text", "value": "Hello, Ana!"}]
    assert (await _run(CliHelloCommandProcessor(), "Bob"))[1] == [{"type": "text", "value": "Hello, Bob!"}]
    assert (await _run(CliHelloCommandProcessor()))[1] == [{"type": "text", "value": "Hello, World!"}]


@pytest.mark.asyncio
async def test_time_utc_iso_with_milliseconds_or_local():
    code, [block] = await _run(CliTimeCommandProcessor(), utc=True)
    assert code == 0 and re.fullmatch(r"UTC: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", block["value"])
    code, [block] = await _run(CliTimeCommandProcessor())
    assert code == 0 and re.fullmatch(r"Local: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d", block["value"])


@pytest.mark.asyncio
async def test_math_add_multiply_and_errors():
    math = CliMathCommandProcessor()
    assert await _run(_sub(math, "add"), a="2", b="3") == (0, [{"type": "text", "value": "2 + 3 = 5"}])
    assert await _run(_sub(math, "multiply"), a="2", b="3.5") == (0, [{"type": "text", "value": "2 * 3.5 = 7"}])
    assert (await _run(_sub(math, "add"), a="0.1", b="0.2"))[1][0]["value"] == "0.1 + 0.2 = 0.30000000000000004"
    code, blocks = await _run(_sub(math, "add"), a="x", b="1")
    assert code == 1
    _error(blocks, "Error: --a and --b must be numbers")
    code, blocks = await _run(math)
    assert code == 1
    _error(blocks, "Error: usage: math add|multiply --a <number> --b <number>")


# -- status, system ----------------------------------------------------------


@pytest.mark.asyncio
async def test_status_typed_key_value():
    code, [kv] = await _run(CliStatusCommandProcessor())
    assert code == 0 and kv["type"] == "key-value"
    entries = kv["entries"]
    assert [e["key"] for e in entries] == ["Server", "Uptime", "OS", "Python"]
    assert entries[0] == {"key": "Server", "value": "Running", "type": "status", "tones": {"Running": "success"}}
    assert entries[1]["type"] == "duration" and isinstance(entries[1]["value"], int)
    code, blocks = await _run(CliStatusCommandProcessor(), version=1)
    assert render_plain_text(blocks).split("\n")[0] == "Server: Running"


@pytest.mark.asyncio
async def test_system_typed_key_value():
    code, [kv] = await _run(CliSystemCommandProcessor())
    assert code == 0
    assert [(e["key"], e.get("type")) for e in kv["entries"]] == [
        ("Hostname", None), ("OS", None), ("Architecture", None), ("CPU cores", "number"),
        ("Memory free", "bytes"), ("Memory total", "bytes"), ("Python", None), ("Server uptime", "duration"),
    ]
    total = next(e for e in kv["entries"] if e["key"] == "Memory total")["value"]
    assert total is None or total > 0


# -- weather ------------------------------------------------------------------

GEO = {"results": [{"name": "Paris", "country": "France", "country_code": "FR", "latitude": 48.85341, "longitude": 2.3488}]}

WX = {
    "utc_offset_seconds": 3600,
    "current": {
        "time": "2026-12-03T11:15", "temperature_2m": 12.4, "apparent_temperature": 9.6, "relative_humidity_2m": 81,
        "weather_code": 2, "wind_speed_10m": 15.2, "wind_direction_10m": 250, "pressure_msl": 1014.6,
        "visibility": 10000,
    },
    "daily": {
        "time": ["2026-12-03", "2026-12-04"], "weather_code": [0, 61], "temperature_2m_max": [8.6, 10.5],
        "temperature_2m_min": [3.6, 5.4], "precipitation_probability_max": [0, 85],
    },
}


@pytest.fixture
def meteo(monkeypatch: pytest.MonkeyPatch):
    """Open-Meteo, faked: the URLs asked for (the geocoder answers an empty list for ``Nowhere``)."""
    calls: list[str] = []

    def fetch(url: str) -> dict:
        calls.append(url)
        if "geocoding-api" in url:
            return {"generationtime_ms": 0.1} if "name=Nowhere&" in url else GEO
        return WX

    monkeypatch.setattr(weather_module, "_fetch_json", fetch)
    return calls


def _weather() -> Any:
    return WeatherModule().processors[0]


@pytest.mark.asyncio
async def test_weather_current_progress_heading_typed_key_value(meteo):
    code, blocks = await _run(_weather(), "Paris")
    assert code == 0 and [u.split("?")[0] for u in meteo] == [
        "https://geocoding-api.open-meteo.com/v1/search", "https://api.open-meteo.com/v1/forecast",
    ]
    assert meteo[0] == "https://geocoding-api.open-meteo.com/v1/search?name=Paris&count=10&language=en&format=json"
    assert meteo[1].startswith("https://api.open-meteo.com/v1/forecast?latitude=48.85341&longitude=2.3488&")
    assert blocks[0] == {"type": "progress", "id": "progress-1", "label": "Fetching the weather for Paris", "done": True}
    assert blocks[1] == {"type": "heading", "text": "Weather for Paris, France", "level": 2}
    assert blocks[2]["entries"][:3] == [
        {"key": "Condition", "value": "Partly cloudy"},
        {"key": "Temperature (°C)", "value": 12, "type": "number"},
        {"key": "Feels like (°C)", "value": 10, "type": "number"},
    ]
    code, v1 = await _run(_sub(_weather(), "current"), "Paris", version=1)
    assert render_plain_text(v1).split("\n") == [
        "Fetching the weather for Paris", "Weather for Paris, France", "Condition: Partly cloudy",
        "Temperature (°C): 12", "Feels like (°C): 10", "Humidity (%): 81", "Wind (km/h): 15", "Wind direction: WSW",
        "Visibility (km): 10", "Pressure (hPa): 1015",
    ]


@pytest.mark.asyncio
async def test_weather_forecast_table(meteo):
    code, blocks = await _run(_sub(_weather(), "forecast"), location="Paris")
    assert code == 0
    assert blocks[1] == {"type": "heading", "text": "3-day forecast for Paris, France", "level": 2}
    table = blocks[2]
    assert [(c["key"], c["type"]) for c in table["columns"]] == [
        ("date", "text"), ("condition", "text"), ("min", "number"), ("max", "number"), ("rain", "number"),
    ]
    assert table["rows"] == [["2026-12-03", "Clear", 4, 9, 0], ["2026-12-04", "Light rain", 5, 11, 85]]


@pytest.mark.asyncio
async def test_weather_failures_end_the_progress_as_failed_and_exit_1(meteo):
    code, blocks = await _run(_weather(), "Nowhere")
    assert code == 1
    assert blocks == [
        {"type": "progress", "id": "progress-1", "label": "Fetching the weather for Nowhere", "done": True,
         "tone": "error"},
        {"type": "text", "value": "Error: failed to fetch weather data: place not found: Nowhere", "style": "error"},
    ]
    code, blocks = await _run(_sub(_weather(), "forecast"), "Nowhere")
    assert code == 1
    assert blocks[1]["value"] == "Error: failed to fetch forecast data: place not found: Nowhere"


# -- http ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_alone_is_a_usage_error():
    code, blocks = await _run(CliHttpCommandProcessor())
    assert code == 1
    _error(blocks, "Error: usage: http get|post <url> [--body <json>] [--headers]")


def test_http_get_still_streams_through_handle_stream_async():
    result = create_qd_server()
    result.builder.add_processor(CliHttpCommandProcessor())
    with TestClient(result.app) as client:
        res = client.post("/api/v1/qd/execute/stream", json={
            "command": "http", "chainCommands": ["get"], "outputVersion": 2,
        })
        events = [json.loads(line[6:]) for line in res.text.split("\n") if line.startswith("data: ")]
        assert {"type": "text", "value": "Usage: http get <url>"} in events
        execute = client.post("/api/v1/qd/execute", json={"command": "http", "chainCommands": ["get"]}).json()
        assert execute["outputs"][0]["value"] == "Usage: http get <url>"
        parent = client.post("/api/v1/qd/execute", json={"command": "http"}).json()
        assert parent["exitCode"] == 1
        assert parent["outputs"] == [
            {"type": "text", "value": "Error: usage: http get|post <url> [--body <json>] [--headers]", "style": "error"},
        ]
