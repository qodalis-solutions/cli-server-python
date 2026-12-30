"""``qodalis.json`` of every server plugin (the manifest that ships in its wheel: ``config`` for the Plugin store and the setup wizard,
``order``, and a hand-written ``setup`` block) matches what its entry (``plugin.py``) declares.  Fails when a file is behind its entry:
run ``python scripts/sync_plugin_config.py``."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
from typing import Any

import pytest

from qodalis_server_abstractions.plugin_setup import parse_plugin_setup_manifest, plugin_setup_plan, qd_plugin_config_manifest
from qodalis_server_abstractions.config import QdConfigSettingDefinition, QdConfigValidation

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "sync_plugin_config.py")
spec = importlib.util.spec_from_file_location("sync_plugin_config", SCRIPT)
sync = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
spec.loader.exec_module(sync)  # type: ignore[union-attr]

PACKAGES = sync.plugin_packages()


@pytest.mark.parametrize("name,package,directory", PACKAGES, ids=[p[0] for p in PACKAGES])
def test_the_manifest_of_a_plugin_is_what_its_entry_declares(name: str, package: str, directory: str) -> None:
    entry = importlib.import_module(f"{package}.plugin")
    current = sync.read_current(directory)
    expected = sync.expected_manifest(current, entry)
    assert current == expected, f"{name}: qodalis.json is behind plugin.py: run python scripts/sync_plugin_config.py"
    if current is not None:
        parse_plugin_setup_manifest(current.get("setup"), on_ignored=lambda why: pytest.fail(f"{name}: {why}"))


def test_the_manifest_of_weather_carries_its_setup_intro() -> None:
    path = os.path.join(sync.ROOT, "weather", "qodalis_server_weather", "qodalis.json")
    with open(path, encoding="utf-8") as f:
        manifest = json.load(f)
    assert manifest["setup"]["intro"].startswith("Weather shows the current weather")
    assert [e["key"] for e in manifest["config"]["entries"]] == ["defaultLocation"]
    assert plugin_setup_plan(manifest).has_setup


def test_the_config_block_is_what_node_writes_for_the_same_settings() -> None:
    settings: list[Any] = [
        QdConfigSettingDefinition(key="apiKey", type="secret", required=True, description="The key"),
        QdConfigSettingDefinition(key="region", type="string", label="Region", default="eu", validation=QdConfigValidation(required=True, max=5), requires_restart=True),
        QdConfigSettingDefinition(key="days", type="number", default=3, advanced=True, unit="d"),
    ]
    assert qd_plugin_config_manifest(settings) == {
        "entries": [
            {"key": "apiKey", "description": "The key", "type": "secret", "default": None, "required": True, "sensitive": True},
            {"key": "region", "label": "Region", "type": "string", "default": "eu", "validation": {"max": 5, "required": True}, "required": True, "requiresRestart": True},
            {"key": "days", "type": "number", "default": 3, "unit": "d", "advanced": True},
        ],
        "needsConfiguration": True,
    }
    assert qd_plugin_config_manifest([QdConfigSettingDefinition(key="x", type="string", required=True, default="v")]) == {
        "entries": [{"key": "x", "type": "string", "default": "v", "required": True}],
    }


def test_a_plugin_with_a_setup_block_but_no_settings_keeps_its_file() -> None:
    class Entry:
        order = None

    current = {"setup": {"intro": "Hello"}}
    assert sync.expected_manifest(current, Entry()) == current
    assert sync.expected_manifest(None, Entry()) is None
    assert sync.expected_manifest({"config": {"entries": []}, "order": 3}, Entry()) is None
