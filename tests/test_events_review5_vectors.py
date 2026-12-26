"""The shared vectors of the third round of reviews (contract 32): ``fixtures/2026-12-26-review5-vectors.json`` (the same file as the Node server's)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import CliEventSubscribersRegistry
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_server_abstractions.events import OFFICIAL_PLUGIN_IDS, is_official_source

from .command_helpers import V1

FILE = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-review5-vectors.json").read_text(encoding="utf-8"))


def test_the_official_list_is_the_shared_one_of_the_plugins_this_server_has():
    folders = {p.name for p in (Path(__file__).resolve().parent.parent / "plugins").iterdir() if p.is_dir()}
    assert set(FILE["officialPlugins"]["ids"]) & folders == set(OFFICIAL_PLUGIN_IDS)
    assert set(OFFICIAL_PLUGIN_IDS) <= set(FILE["officialPlugins"]["ids"])


@pytest.mark.parametrize("case", FILE["officialPlugins"]["cases"], ids=lambda c: c["source"] or "empty")
def test_official_sources(case):
    # Node names a plugin ``@qodalis/cli-server-plugin-<id>``; Python's distribution is ``qodalis-cli-server-plugin-<id>``
    source = case["source"]
    mapped = source.replace("@qodalis/cli-server-plugin-", "qodalis-cli-server-plugin-") if source.startswith("@qodalis/cli-server-plugin-") else source
    if source.startswith("@"):  # another scope never maps onto a Python distribution name
        mapped = source.replace("@", "at-").replace("/", "-") if not source.startswith("@qodalis/cli-server-plugin-") else mapped
    assert is_official_source(mapped) is case["official"]


@pytest.mark.parametrize("case", FILE["providerEntries"]["cases"], ids=lambda c: c["name"])
def test_provider_entries(case):
    bus = CliEventBus()
    registry = CliEventSubscribersRegistry(lambda: bus, lambda: [])
    registry.for_source("acme").register(None, lambda: [case["entry"]])
    entries, incomplete = asyncio.run(registry.collect())
    kept = [e for e in entries if e.get("source") == "acme"]
    assert (len(kept) == 1, incomplete) == (case["valid"], not case["valid"])


@pytest.mark.parametrize("case", FILE["internalFlag"]["cases"], ids=lambda c: c["query"] or "absent")
def test_the_internal_flag_of_the_stats(case):
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    with TestClient(cli.app) as c:
        assert c.get(f"{V1}/events/stats" + (f"?{case['query']}" if case["query"] else "")).status_code == case["status"]


# -- contract 33: the audience of a released scheduled event ---------------------------------------------------------------------


@pytest.mark.parametrize("case", FILE["releasedAudience"]["cases"], ids=lambda c: c["name"])
def test_released_audience(case):
    from .command_helpers import add_users, protect
    from .test_events_queues_api import E, bearer

    cli = create_cli_server(CliServerOptions())
    protect(cli)
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["events:read"]})
        root = bearer(tokens["root"])
        declared = {"type": "app:note", "description": "n", "audience": "authenticated", "publishable": True}
        assert c.post(f"{E}/types", headers=root, json=declared).status_code == 201
        assert c.post(f"{E}/publish", headers=root, json={"type": "app:note", "data": {}, "delaySeconds": 0.2}).status_code == 201
        if case["change"] == "narrow":
            assert c.put(f"{E}/types/app:note", headers=root, json={**declared, "audience": {"permission": "secret:read"}}).status_code == 200
        if case["change"] == "delete":
            assert c.delete(f"{E}/types/app:note", headers=root).status_code == 204
        c.portal.call(asyncio.sleep, 0.3)
        c.portal.call(cli.event_bus.sweep_scheduled)

        def seen(token: str) -> int:
            res = c.get(f"{E}/history?type=app:note", headers=bearer(token))
            assert res.status_code == 200
            return res.json()["total"]

        assert seen(tokens["reader"]) == (1 if case["readerSees"] else 0)
        assert seen(tokens["root"]) == (1 if case["adminSees"] else 0)


# -- contract 34: the bodies of the older dead-letter routes ---------------------------------------------------------------------


def _bodies():
    return [(action, case) for action in ("replay", "discard") for case in FILE["oldDeadLetterBodies"]["cases"]]


@pytest.mark.parametrize("action,case", _bodies(), ids=lambda v: v if isinstance(v, str) else repr(v["body"]))
def test_old_dead_letter_bodies(action, case):
    from .test_events_dead_letter_old_routes import failing_group
    from .test_events_queues_api import E, server

    cli, _sink = server()
    with TestClient(cli.app) as c:
        failing_group(cli, c, "w.work")
        # one dead letter (the helper publishes three; a single-letter group is not needed to see a 400 leave them alone)
        before = len(c.portal.call(cli.event_bus.dead_letters, "w.work", 1, 50)[0])
        res = c.post(f"{E}/dead-letters/{action}", json={"group": "w.work", **case["body"]})
        assert res.status_code == case["status"], res.text
        if "code" in case:
            assert res.json()["code"] == case["code"]
        if case["status"] == 400:  # a refused body leaves the letters where they are
            assert len(c.portal.call(cli.event_bus.dead_letters, "w.work", 1, 50)[0]) == before
        if "ids" not in case["body"]:  # the same `before` on the group actions
            all_ = c.post(f"{E}/groups/w.work/dead-letters/{action}-all", json=case["body"])
            assert all_.status_code == case["status"], all_.text
            if "code" in case:
                assert all_.json()["code"] == case["code"]
