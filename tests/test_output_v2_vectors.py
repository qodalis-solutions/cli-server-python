"""The shared output v2 vectors (``fixtures/output-v2-vectors.json``, copied from
web-cli/docs/superpowers/specs/2026-12-03-server-output-v2-vectors.json): the same file runs on the Node and .NET
servers."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_cli_server_abstractions import (
    CliCollectingOutput,
    collect_blocks,
    downgrade_output,
    downgrade_sequence,
    format_cell,
)

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "output-v2-vectors.json")
_SPEC_COPY = os.path.join(
    os.path.dirname(__file__), "..", "..", "web-cli", "docs", "superpowers", "specs",
    "2026-12-03-server-output-v2-vectors.json",
)

with open(_FIXTURE, encoding="utf-8") as _f:
    VECTORS = json.load(_f)


def test_copy_matches_the_spec_when_present() -> None:
    if not os.path.exists(_SPEC_COPY):
        pytest.skip("web-cli is not next to this repo")
    with open(_SPEC_COPY, encoding="utf-8") as f:
        assert json.load(f) == VECTORS


@pytest.mark.parametrize("case", VECTORS["cells"], ids=lambda c: f"{c['type']}:{json.dumps(c['value'])}")
def test_format_cell(case: dict) -> None:
    assert format_cell(case["type"], case["value"]) == case["plain"]


@pytest.mark.parametrize("case", VECTORS["downgrade"], ids=lambda c: c["name"])
def test_downgrade(case: dict) -> None:
    assert downgrade_output(case["block"]) == case["v1"]


@pytest.mark.parametrize("case", VECTORS["sequence"], ids=lambda c: c["name"])
def test_sequence(case: dict) -> None:
    assert downgrade_sequence(case["blocks"]) == case["v1"]
    assert collect_blocks(case["blocks"]) == case["collectedV2"]


@pytest.mark.parametrize("case", VECTORS["sequence"], ids=lambda c: c["name"])
def test_sequence_through_the_output(case: dict) -> None:
    v1 = CliCollectingOutput(version=1)
    v2 = CliCollectingOutput(version=2)
    for block in case["blocks"]:
        v1.emit(block)
        v2.emit(block)
    assert v1.blocks == case["v1"]
    assert v2.blocks == case["collectedV2"]


def test_float_integers_print_like_json() -> None:
    assert format_cell("number", 2.0) == "2"
    assert format_cell("number", 1e21) == "1e+21"
    assert format_cell("number", 1e-7) == "1e-7"
    assert format_cell("bytes", 1023.0) == "1023 B"
    assert format_cell("duration", 1999) == "1.9 s"
    assert format_cell("bytes", 1024 * 1.99999) == "1.9 KB"
    assert format_cell("number", "x") == "x"
    assert format_cell("bool", "maybe") == "maybe"
    assert format_cell("tags", "a") == "a"
