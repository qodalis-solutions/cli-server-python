"""The vectors shared with the Node and .NET servers: what a heartbeat from a peer may be, the numbers added over copies, the problems with their 60 s
grace (contract 29.1).  Every case is compared as whole JSON."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_server.events.copies import ProblemTracker, consumers_of, sum_events, validate_heartbeat

V = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-copies-vectors.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", V["heartbeatValidation"], ids=lambda c: c["name"][:70])
def test_heartbeat_validation(case):
    assert validate_heartbeat(case["input"], case["bytes"]) == case["expected"]


@pytest.mark.parametrize("case", V["sumEvents"]["cases"], ids=lambda c: c["name"][:70])
def test_sum_over_copies(case):
    total = sum_events(case["heartbeats"])
    got = {
        "published": total["published"], "delivered": total["delivered"], "failed": total["failed"],
        "groups": sorted(total["groups"].values(), key=lambda g: g["group"]),
        "types": sorted(({"type": t, "published": n} for t, n in total["types"].items()), key=lambda t: t["type"]),
    }
    assert got == case["expected"]


@pytest.mark.parametrize("case", V["sumEvents"]["consumers"], ids=lambda c: c["group"])
def test_consumers_of(case):
    assert consumers_of(case["heartbeats"], case["group"]) == case["expected"]


def full(copy: dict, index: int) -> dict:
    return {"instanceId": f"c{index}", "role": "all", "startedAt": "2026-12-26T10:00:00.000Z", "host": "", "health": [], "status": {"cpu": None, "memory": None},
            "events": {"published": 0, "delivered": 0, "failed": 0, "groups": [], "types": []}, **copy}


@pytest.mark.parametrize("case", V["problems"]["cases"], ids=lambda c: c["name"][:70])
def test_problems_over_a_timeline(case):
    tracker = ProblemTracker(V["problems"]["graceMs"])
    started_at = 0
    for step in case["steps"]:
        started_at = step.get("startedAt", started_at)
        copies = [full(c, i) for i, c in enumerate(step["copies"])]
        got = tracker.observe(step["at"], started_at, step.get("suppressed") is True, copies, step["backlog"])
        assert [p["key"] for p in got] == step["expect"], f"at {step['at']}"
