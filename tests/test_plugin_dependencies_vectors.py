"""The shared test vectors of plugin dependencies (``fixtures/plugin-dependencies-vectors.json``, copied from
web-cli/docs/superpowers/specs/2026-12-02-plugin-dependencies-vectors.json): the same file runs on the Node and .NET
servers."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from qodalis_cli_server_abstractions import (
    blocking_plugin_dependencies,
    compare_plugin_versions,
    is_valid_plugin_version_range,
    normalize_plugin_dependencies,
    normalize_plugin_version,
    plugin_dependencies_at_load,
    plugin_dependency_problems,
    plugin_id_of_package,
    resolve_plugin_dependencies,
    satisfies_plugin_version_range,
)

with open(os.path.join(os.path.dirname(__file__), "fixtures", "plugin-dependencies-vectors.json"), encoding="utf-8") as _f:
    VECTORS = json.load(_f)

SCENARIOS = VECTORS["resolution"]["scenarios"]


def with_defaults(p: dict[str, Any]) -> dict[str, Any]:
    """The vectors' defaults: version 1.0.0, order 50, source code."""
    return {"version": "1.0.0", "order": 50, "source": "code", **p}


def simulate_load(scenario: dict[str, Any]) -> tuple[Any, list[str]]:
    """Loads in order like the server does: a plugin whose hard dependency did not load is not-loaded."""
    plugins = [with_defaults(p) for p in scenario["plugins"]]
    resolution = resolve_plugin_dependencies(plugins, scenario.get("host") or [])
    status: dict[str, str] = {pid: "needs-dependencies" for pid in resolution.blocked}
    not_loaded: list[str] = []
    host = {h["id"] for h in scenario.get("host") or []}
    fail = scenario.get("failAtLoad") or []
    for i in resolution.indexes:
        pid = plugins[i]["id"]
        deps = plugin_dependencies_at_load(
            resolution.plugins[i].dependencies, lambda x: status.get(x) == "loaded", lambda x: x in host,
        )
        if any(d["status"] == "not-loaded" for d in deps):
            status[pid] = "needs-dependencies"
            not_loaded.append(pid)
        else:
            status[pid] = "failed" if pid in fail else "loaded"
    return resolution, not_loaded


@pytest.mark.parametrize("case", VECTORS["normalize"], ids=lambda c: c["input"])
def test_normalize(case):
    assert normalize_plugin_version(case["input"]) == case["output"]


@pytest.mark.parametrize("case", VECTORS["ranges"], ids=lambda c: f'"{c["range"]}" {c["version"]}')
def test_ranges(case):
    assert satisfies_plugin_version_range(case["version"], case["range"]) is case["satisfies"]


@pytest.mark.parametrize("range_", VECTORS["invalidRanges"])
def test_invalid_ranges(range_):
    assert is_valid_plugin_version_range(range_) is False
    assert satisfies_plugin_version_range("1.0.0", range_) is False


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["name"] for s in SCENARIOS])
def test_resolution(scenario):
    resolution, not_loaded = simulate_load(scenario)
    expected = scenario["expected"]
    assert resolution.order == expected["order"]
    blocked = {pid: [{"id": d["id"], "status": d["status"]} for d in deps] for pid, deps in resolution.blocked.items()}
    assert blocked == expected["blocked"]
    for pid, order in (expected.get("effectiveOrder") or {}).items():
        assert resolution.effective_order[pid] == order, pid
    assert not_loaded == (expected.get("notLoaded") or [])


# --------------------------------------------------------------------------- the module


def test_compares_versions_by_semver_precedence():
    assert compare_plugin_versions("1.0.0-beta.100", "1.0.0-beta.36") == 1
    assert compare_plugin_versions("1.0.0", "1.0.0-rc.1") == 1
    assert compare_plugin_versions("1.0.0b35", "1.0.0-beta.35") == 0
    assert compare_plugin_versions("not-a-version", "0.0.1") == -1


def test_normalizes_declarations_the_entry_wins_per_field_the_before_form_as_a_string_bad_values_kept_as_invalid():
    d = normalize_plugin_dependencies(
        {"requires": {"a": "*"}, "optional": {"s": "*"}, "provides": ["x"]},
        {"requires": {"users": {"range": ">=1.0", "order": "before"}, "b": {"range": 5}, "c": 7}, "provides": ["Bad Name", "ok.cap"]},
    )
    assert d == {
        "requires": {"users": "before:>=1.0", "b": "invalid", "c": "invalid"},
        "optional": {"s": "*"},
        "requiresCapability": [],
        "provides": ["ok.cap"],
    }


def test_normalizes_the_python_names_of_an_entry_info():
    from qodalis_cli_server_abstractions import CliPluginEntryInfo

    info = CliPluginEntryInfo(id="store", package="acme-store", requires_capability=["messaging.email"], provides=["shop"])
    d = normalize_plugin_dependencies({"requiresCapability": ["other"], "requires": {"a": "*"}}, info)
    assert d == {"requires": {"a": "*"}, "optional": {}, "requiresCapability": ["messaging.email"], "provides": ["shop"]}


def test_marks_invalid_ids_capabilities_and_the_invalid_form_as_invalid():
    r = resolve_plugin_dependencies([{"id": "a", "requires": {"Bad Id": "*", "b": 7}, "requiresCapability": ["NOPE"]}, {"id": "b"}])
    assert [(d["id"], d["status"]) for d in r.blocked["a"]] == [("Bad Id", "invalid"), ("b", "invalid"), ("NOPE", "invalid")]


def test_accepts_the_before_string_form_and_reports_dependents():
    r = resolve_plugin_dependencies([
        {"id": "users", "order": 10, "version": "1.0.0"},
        {"id": "users-postgres", "order": 5, "requires": {"users": "before:>=1.0"}},
        {"id": "portal", "requiresCapability": ["users"]},
    ])
    assert r.order == ["users-postgres", "users", "portal"]
    assert r.plugins[0].dependents == ["users-postgres", "portal"]
    assert r.plugins[1].dependencies == [
        {"kind": "requires", "id": "users", "range": ">=1.0", "order": "before", "status": "ok", "version": "1.0.0"},
    ]


def test_describes_the_problems_in_one_line():
    r = resolve_plugin_dependencies([
        {"id": "store", "requires": {"contacts": "*", "messaging": ">=1.2"}}, {"id": "messaging", "version": "1.1.0"},
    ])
    assert plugin_dependency_problems(r.blocked["store"]) == "contacts (missing), messaging >=1.2 (found 1.1.0)"
    # never an optional dependency, present or not
    with_optional = resolve_plugin_dependencies([{"id": "store", "requires": {"contacts": "*"}, "optional": {"search": "*"}}])
    assert plugin_dependency_problems(with_optional.plugins[0].dependencies) == "contacts (missing)"
    assert blocking_plugin_dependencies(with_optional.plugins[0].dependencies) == [with_optional.plugins[0].dependencies[0]]
    assert [d["message"] for d in r.blocked["store"]] == [
        "needs contacts: not installed", "needs messaging >=1.2: 1.1.0 is installed",
    ]


def test_derives_the_id_of_a_host_package():
    assert plugin_id_of_package("@qodalis/cli-server-plugin-users") == "users"
    assert plugin_id_of_package("qodalis-cli-server-plugin-users-postgres") == "users-postgres"
    assert plugin_id_of_package("Qodalis.Cli.Plugin.Users.Postgres") == "users-postgres"
    assert plugin_id_of_package("@acme/billing") == "billing"
