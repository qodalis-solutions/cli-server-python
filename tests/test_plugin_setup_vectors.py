"""The shared test vectors of the plugin setup plan (``fixtures/plugin-setup-vectors.json``, copied from
web-cli/docs/superpowers/specs/2026-12-30-plugin-setup-vectors.json): the same file runs on the Node and .NET servers."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_server_abstractions import parse_plugin_setup_manifest, plugin_setup_plan

with open(os.path.join(os.path.dirname(__file__), "fixtures", "plugin-setup-vectors.json"), encoding="utf-8") as _f:
    VECTORS = json.load(_f)


@pytest.mark.parametrize("case", VECTORS["plans"], ids=lambda c: c["name"])
def test_plan(case):
    options = case.get("options") or {}
    plan = plugin_setup_plan(
        case["qodalis"],
        users_plugin=options.get("usersPlugin", False),
        can_update_groups=options.get("canUpdateGroups", True),
        held=options.get("held"),
    )
    assert plan.to_dict() == case["expected"]


def test_reports_why_a_malformed_block_is_ignored_and_never_raises():
    reasons: list[str] = []
    assert parse_plugin_setup_manifest({"intro": 3}, reasons.append) is None
    assert parse_plugin_setup_manifest("x", reasons.append) is None
    assert len(reasons) == 2
    assert parse_plugin_setup_manifest(None) is None


def test_keeps_the_fields_and_drops_duplicates_and_unknown_ones():
    parsed = parse_plugin_setup_manifest({
        "intro": "hi", "intros": {"ro": "salut"}, "docs": "https://a.example/x", "extra": 1,
        "permissions": [{"name": "a:b", "groups": ["users", "users"]}, {"name": "a:b"}],
    })
    assert parsed.intro == "hi"
    assert parsed.intros == {"ro": "salut"}
    assert parsed.docs == "https://a.example/x"
    assert [p.to_dict() for p in parsed.permissions] == [{"name": "a:b", "groups": ["users"]}]


def test_rejects_an_intro_of_more_than_500_characters():
    assert parse_plugin_setup_manifest({"intro": "x" * 501}) is None
    assert len(parse_plugin_setup_manifest({"intro": "x" * 500}).intro) == 500
