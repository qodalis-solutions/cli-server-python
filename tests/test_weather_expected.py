"""The weather plugin against the shared fixtures (``plugins/weather/fixtures``, copied from the Node server): every
scenario is replayed with a fake fetch and compared with the expected files: the URLs requested, the REST answers (as
parsed JSON) and the command transcripts (output version 2 and 1, byte for byte)."""

from __future__ import annotations

import json
import os

import pytest

from tests.weather_transcripts import (
    EXPECTED_DIR,
    SCENARIOS,
    command_line,
    command_transcript,
    read_expected,
    requests_of,
    rest_answer,
)

NAMES = [s["name"] for s in SCENARIOS]


def test_the_scenarios_are_the_fixtures_seven():
    assert NAMES == [
        "london", "paris-france", "coordinates", "not-found", "missing-values", "integer-coordinates",
        "rounding-midpoints",
    ]


def test_the_requested_urls_match():
    expected = json.loads(read_expected("requests.json"))
    assert {s["name"]: requests_of(s) for s in SCENARIOS} == expected


def test_no_rest_file_is_left_over():
    files = sorted(os.listdir(os.path.join(EXPECTED_DIR, "rest")))
    assert files == sorted(f"{n}.{route}.json" for n in NAMES for route in ("current", "forecast"))


@pytest.mark.parametrize("route", ["current", "forecast"])
@pytest.mark.parametrize("scenario", SCENARIOS, ids=NAMES)
def test_the_rest_answers_match_as_parsed_json(scenario, route):
    expected = json.loads(read_expected(f"rest/{scenario['name']}.{route}.json"))
    assert rest_answer(scenario, route) == expected


@pytest.mark.parametrize("version", [2, 1])
def test_the_command_transcripts_match_byte_for_byte(version):
    lines = [command_transcript(s, sub, version) for s in SCENARIOS for sub in ("current", "forecast")]
    expected = read_expected(f"commands.v{version}.jsonl")
    assert len(lines) == len(SCENARIOS) * 2
    assert expected.endswith("\n") and len(expected.rstrip("\n").split("\n")) == len(lines)
    for line, want in zip(lines, expected.rstrip("\n").split("\n")):
        assert line == want
    assert "\n".join(lines) + "\n" == expected


def test_the_transcripts_name_their_commands():
    first = json.loads(read_expected("commands.v2.jsonl").split("\n")[0])
    assert first["command"] == command_line(SCENARIOS[0], "current")
