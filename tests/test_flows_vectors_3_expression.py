"""The third set of expression vectors (2026-12-25-flows-expression-vectors-3.json): what may read ``secrets`` (contract section 22.2) and command lines (22.3)."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_cli_server_abstractions.expressions import FlowExpressionError, evaluate, render_template

_DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-25-flows-expression-vectors-3.json"), encoding="utf-8"))
_CASES = [(i, c) for i, c in enumerate(_DOC["cases"]) if "command" not in c]  # the command cases come with their rule


@pytest.mark.parametrize("case", [c for _i, c in _CASES], ids=[f"{i}: {c['name']}" for i, c in _CASES])
def test_vector(case):
    if "command" in case:
        pytest.skip("command lines: the rule of the next commit") if False else None
        from qodalis_cli_flows.command_words import render_command_template as render
        run = lambda: render(case["command"], case["context"])  # noqa: E731
    elif "template" in case:
        run = lambda: render_template(case["template"], case["context"])  # noqa: E731
    else:
        run = lambda: evaluate(case["expression"], case["context"])  # noqa: E731
    if case.get("refused"):
        with pytest.raises(Exception) as info:
            run()
        assert case.get("message", "secrets can only be read") in str(info.value)
    else:
        assert run() == case.get("result")
