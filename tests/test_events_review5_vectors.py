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
