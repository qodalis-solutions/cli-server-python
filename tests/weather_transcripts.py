"""The expected answers of the weather plugin for its fixtures (``plugins/weather/fixtures``): the URLs requested, the REST
answers and the ``/execute`` answers of the commands (output version 2 and 1).  The scenarios and the expected files are
the Node plugin's (``cli-server-node/src/__tests__/weather/transcripts.ts``); this server must produce the same files:
the commands byte for byte, the REST answers as parsed JSON."""

from __future__ import annotations

import json
import os
from typing import Any, Callable
from urllib.parse import quote, urlparse

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_weather import CliWeatherBuilder
from tests.command_helpers import run_command

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "plugins", "weather", "fixtures")
EXPECTED_DIR = os.path.join(FIXTURES_DIR, "expected")
API = "/api/v1/qcli/weather"

with open(os.path.join(FIXTURES_DIR, "scenarios.json"), encoding="utf-8") as _f:
    SCENARIOS: list[dict[str, Any]] = json.load(_f)


def fixture(file: str | None) -> Any:
    assert file, "the scenario has no fixture for this request"
    with open(os.path.join(FIXTURES_DIR, "api", file), encoding="utf-8") as f:
        return json.load(f)


def scenario_fetch(scenario: dict[str, Any]) -> tuple[Callable[[str], Any], list[str]]:
    """A fetch answering the scenario's fixtures by host, recording the URLs."""
    urls: list[str] = []

    def fetch(url: str) -> Any:
        urls.append(url)
        geocoding = urlparse(url).hostname == "geocoding-api.open-meteo.com"
        return fixture(scenario["geocoding"] if geocoding else scenario["forecast"])

    return fetch, urls


def with_server(scenario: dict[str, Any], run: Callable[[TestClient, Any, list[str]], Any]) -> Any:
    fetch, urls = scenario_fetch(scenario)
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(CliWeatherBuilder().set_fetch(fetch).set_console_dir(False).build())
    with TestClient(result.app) as client:
        return run(client, result, urls)


def requests_of(scenario: dict[str, Any]) -> list[str]:
    """The URLs a scenario requests for ``/current`` (the forecast route requests the same)."""
    return with_server(scenario, lambda c, _r, urls: (c.get(f"{API}/current", params={"location": scenario["place"]}), urls)[1])


def rest_answer(scenario: dict[str, Any], route: str) -> dict[str, Any]:
    """``{ request, status, body }`` of a route for the scenario's place."""
    def run(client: TestClient, _result: Any, _urls: list[str]) -> dict[str, Any]:
        res = client.get(f"{API}/{route}", params={"location": scenario["place"]})
        return {
            "request": f"GET {API}/{route}?location={quote(scenario['place'], safe='-_.!~*()' + chr(39))}",
            "status": res.status_code,
            "body": res.json(),
        }

    return with_server(scenario, run)


def command_line(scenario: dict[str, Any], sub: str) -> str:
    return f'weather {sub} "{scenario["place"]}"'


def command_transcript(scenario: dict[str, Any], sub: str, version: int) -> str:
    """One line of ``commands.v<version>.jsonl``: ``{ command, exitCode, outputs }``, as JavaScript prints it."""
    line = command_line(scenario, sub)
    res = with_server(scenario, lambda c, result, _u: run_command(c, result, line, output_version=version))
    assert res.status == 200 and isinstance(res.body.get("outputs"), list), f"/execute answered {res.status} for {line}"
    entry = {"command": line, "exitCode": res.body.get("exitCode") or 0, "outputs": res.body["outputs"]}
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False)


def read_expected(file: str) -> str:
    with open(os.path.join(EXPECTED_DIR, file), encoding="utf-8", newline="") as f:
        return f.read()
