"""The shared expression vectors (contract section 5): every case must pass, none skipped."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime

import pytest

from qodalis_cli_server_abstractions.expressions import FlowExpressionError, evaluate, render_template

_DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-24-flows-expression-vectors.json"), encoding="utf-8"))
_NOW = datetime.fromisoformat(_DOC["now"].replace("Z", "+00:00"))


def same(actual, expected) -> bool:
    if isinstance(expected, bool) or expected is None or isinstance(expected, str):
        return type(actual) is type(expected) and actual == expected
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and float(actual) == float(expected)
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(same(a, e) for a, e in zip(actual, expected))
    if isinstance(expected, dict):
        return isinstance(actual, dict) and set(actual) == set(expected) and all(same(actual[k], expected[k]) for k in expected)
    return False


@pytest.mark.parametrize("case", _DOC["cases"], ids=[c["name"] for c in _DOC["cases"]])
def test_vector(case):
    context = case.get("context", {})
    run = (lambda: evaluate(case["expression"], context, lambda: _NOW)) if "expression" in case else (lambda: render_template(case["template"], context, lambda: _NOW))
    if "error" in case:
        with pytest.raises(FlowExpressionError) as info:
            run()
        assert info.value.code == case["error"]["code"]
        if "position" in case["error"]:
            assert info.value.position == case["error"]["position"]
    else:
        assert same(run(), case["result"])
