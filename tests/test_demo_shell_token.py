"""The demo reads ``QD_SHELL_TOKEN`` as the token of the shell (the Node and .NET demo hosts do the same; the libraries take it from the options)."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "demo"))

from demo_shell import shell_token_from_env  # noqa: E402
from qodalis_server import QdShellOptions  # noqa: E402
from qodalis_server.shell_security import MODE_TOKEN, resolve_mode  # noqa: E402


def test_unset_or_blank_is_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QD_SHELL_TOKEN", raising=False)
    assert shell_token_from_env() is None
    monkeypatch.setenv("QD_SHELL_TOKEN", "   ")
    assert shell_token_from_env() is None


def test_the_value_is_trimmed_and_is_the_token_of_token_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QD_SHELL_TOKEN", "  a-long-random-secret \n")
    token = shell_token_from_env()
    assert token == "a-long-random-secret"
    assert resolve_mode(QdShellOptions(token=token), has_provider=False) == MODE_TOKEN
