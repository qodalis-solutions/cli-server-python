"""Strict comparison of vector answers: by JSON text, so ``1400.0`` is not ``1400`` (the expression language follows JavaScript numbers)."""

from __future__ import annotations

import json

from qodalis_cli_server_abstractions.expressions import whole_numbers


def text(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def same_json(actual, expected) -> bool:
    """``expected`` as JavaScript would read the fixture (``2.0`` is ``2``); both compared as JSON text."""
    return text(actual) == text(whole_numbers(expected))
