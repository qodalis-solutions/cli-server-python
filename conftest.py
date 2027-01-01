"""Collection rules of the whole repository (``tests/`` and the tests inside ``plugins/``):

* ``heavy`` tests (scale or timing by purpose, see ``pyproject.toml``) are left out unless a ``-m`` expression is given (``pytest -m heavy``),
  a test is named by its node id, or ``QD_RUN_HEAVY=1`` is set.
* ``QD_TEST_SHARD=<i>/<n>`` keeps only the test files of shard ``i`` of ``n`` (CI's Build & Test runs four); see ``tests/shard_plan.py``.
"""

from __future__ import annotations

import os
from collections import Counter

from typing import Any

import pytest

from tests import shard_plan


_LOADS = pytest.StashKey[list]()


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    loads = config.stash.get(_LOADS, None)
    if loads:
        terminalreporter.write_line("qd test shards, estimated seconds: " + ", ".join(f"{i + 1}/{len(loads)} = {load:.0f}" for i, load in enumerate(loads)))


def _relative(config: pytest.Config, item: pytest.Item) -> str:
    try:
        return item.path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return item.path.as_posix()


def pytest_report_header(config: pytest.Config) -> str | None:
    shard = shard_plan.from_environment()
    return f"qd test shard: {shard[0]}/{shard[1]}" if shard else None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    deselected: list[pytest.Item] = []

    # Heavy tests: only on request.  An explicit ``-m`` wins (``-m heavy`` runs them, ``-m "heavy or not heavy"`` runs all).
    named_by_id = any("::" in str(arg) for arg in config.args)
    if not config.option.markexpr and not named_by_id and os.environ.get("QD_RUN_HEAVY") != "1":
        kept = []
        for item in items:
            (deselected if item.get_closest_marker("heavy") else kept).append(item)
        items[:] = kept

    shard = shard_plan.from_environment()
    if shard is not None and not named_by_id:
        index, count = shard
        files = Counter(_relative(config, item) for item in items)
        plan = shard_plan.assign(dict(files), count)
        config.stash[_LOADS] = shard_plan.shard_loads(dict(files), count)
        kept = []
        for item in items:
            (kept if plan[_relative(config, item)] == index else deselected).append(item)
        items[:] = kept

    if deselected:
        config.hook.pytest_deselected(items=deselected)
