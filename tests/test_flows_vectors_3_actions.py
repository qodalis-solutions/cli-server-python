"""The shared custom action vectors (2026-12-25-flows-actions-vectors-3.json): the definition text read, validated and canonicalized."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_server_flows.actions.model import canonicalize_action, validate_action
from qodalis_server_flows.actions.parse import parse_action_text

_DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-25-flows-actions-vectors-3.json"), encoding="utf-8"))


@pytest.mark.parametrize("case", _DOC["cases"], ids=[f"{i}: {c['name']}" for i, c in enumerate(_DOC["cases"])])
def test_vector(case):
    parsed = parse_action_text(case["text"])
    issues = sorted(({"code": i["code"], "field": i["field"]} for i in validate_action(parsed)), key=lambda i: i["field"])
    assert issues == sorted(case["issues"], key=lambda i: i["field"])
    if not case["issues"]:
        assert canonicalize_action(parsed) == case["canonical"]
