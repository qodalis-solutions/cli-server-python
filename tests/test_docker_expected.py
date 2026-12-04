"""The committed expected answers of the Docker plugin (``plugins/docker/fixtures/expected``, copied from the Node plugin) are
what this server produces for the fixtures: the ``/execute`` answers of the commands for output version 2 and 1 (compared byte
for byte, line by line) and the REST answers (compared as parsed JSON)."""

from __future__ import annotations

import json
import os

import pytest

from .docker_fake_engine import FIXTURES_DIR
from .docker_transcripts import COMMAND_SCENARIOS, REST_SCENARIOS, command_label, command_line, rest_answer

EXPECTED = os.path.join(FIXTURES_DIR, "expected")


def _lines(name: str) -> list[str]:
    with open(os.path.join(EXPECTED, name), encoding="utf-8") as f:
        return f.read().rstrip("\n").split("\n")


V2, V1 = _lines("commands.v2.jsonl"), _lines("commands.v1.jsonl")


def test_the_scenarios_are_the_ones_of_the_files() -> None:
    assert len(V2) == len(V1) == len(COMMAND_SCENARIOS)
    assert [json.loads(line)["command"] for line in V2] == [command_label(s) for s in COMMAND_SCENARIOS]
    committed = sorted(os.listdir(os.path.join(EXPECTED, "rest")))
    assert committed == sorted(f"{s['name']}.json" for s in REST_SCENARIOS)


@pytest.mark.parametrize("index", range(len(COMMAND_SCENARIOS)), ids=[command_label(s) for s in COMMAND_SCENARIOS])
def test_command_transcripts_match_byte_for_byte(index: int) -> None:
    scenario = COMMAND_SCENARIOS[index]
    for version, expected in ((2, V2[index]), (1, V1[index])):
        actual = command_line(scenario, version)
        assert actual == expected, f"output version {version}: {scenario['line']}"


@pytest.mark.parametrize("scenario", REST_SCENARIOS, ids=[s["name"] for s in REST_SCENARIOS])
def test_rest_answers_match(scenario: dict) -> None:
    with open(os.path.join(EXPECTED, "rest", f"{scenario['name']}.json"), encoding="utf-8") as f:
        expected = json.load(f)
    assert json.loads(rest_answer(scenario)) == expected


def test_the_transcripts_hold_no_secret_and_no_temporary_path() -> None:
    import re

    text = "\n".join(V2) + "".join(
        open(os.path.join(EXPECTED, "rest", f), encoding="utf-8").read() for f in os.listdir(os.path.join(EXPECTED, "rest"))
    )
    for secret in ("hunter2", "tok_live_12345", "s3cret", "prodpass", "very-secret"):
        assert secret not in text
    assert not re.search(r"/tmp/|/var/folders/", text)
    assert not re.search(r"127\.0\.0\.1:\d{4,5}", text)
