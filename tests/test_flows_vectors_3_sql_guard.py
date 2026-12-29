"""The shared read-only SQL vectors (2026-12-25-flows-sql-guard-vectors-3.json): the check of databases.query, per dialect."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_server_databases.flow_steps import not_read_only

_DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-25-flows-sql-guard-vectors-3.json"), encoding="utf-8"))


@pytest.mark.parametrize("case", _DOC["cases"], ids=[f"{i}: {c['name']}" for i, c in enumerate(_DOC["cases"])])
def test_vector(case):
    problem = not_read_only(case["sql"], case["dialect"])
    assert (problem is not None) == case["refused"], problem
    if case.get("why"):
        assert case["why"].lower() in problem.lower()
