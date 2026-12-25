"""The third set of engine vectors (2026-12-25-flows-engine-vectors-3.json): the rules of the code review of 2026-12-25 (contract section 22), run by the
harness of the second set."""

from __future__ import annotations

import json
import os

import pytest

from .json_text import same_json
from .test_flows_vectors_2_engine import run_case

FILE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-25-flows-engine-vectors-3.json")))


@pytest.mark.parametrize("index", range(len(FILE["cases"])))
@pytest.mark.asyncio
async def test_engine_vector_3(index: int) -> None:
    c = FILE["cases"][index]
    actual = await run_case(c)
    want = c["expect"]
    assert actual["status"] == want["status"], c["name"]
    if want.get("error"):
        got = {"code": actual.get("error", {}).get("code"), **({"nodeId": actual.get("error", {}).get("nodeId")} if want["error"].get("nodeId") else {}),
               **({"message": actual.get("error", {}).get("message")} if want["error"].get("message") is not None else {})}
        assert got == want["error"], c["name"]
    else:
        assert "error" not in actual, c["name"]
    assert same_json(actual["output"], want["output"]), c["name"]
    assert same_json(actual["vars"], want["vars"]), c["name"]
    assert actual["steps"] == want["steps"], c["name"]
    if want.get("refusals"):
        assert actual.get("refusals") == want["refusals"], c["name"]
    assert actual["tasks"] == want["tasks"], c["name"]
    assert same_json(actual["runs"], want["runs"]), c["name"]
    if want.get("requests") is not None:
        assert actual["requests"] == want["requests"], c["name"]
    if want.get("pauses") is not None:
        assert actual["pauses"] == want["pauses"], c["name"]
    if want.get("traces") is not None:
        assert same_json(actual["traces"], want["traces"]), c["name"]
    if want.get("leaked") is not None:
        assert actual["leaked"] is want["leaked"], c["name"]
