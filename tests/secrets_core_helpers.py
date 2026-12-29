"""Shared by the tests of access rules, folders and environments: a vault over a temporary folder, the fixture, and error codes."""

from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Optional

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli.secrets.secret_usage import SecretUsageStore
from qodalis_cli_server_abstractions import CliSecretError

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json")


def fixture() -> dict[str, Any]:
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


class Log:
    def debug(self, *a: Any) -> None: ...

    info = warning = error = debug


KEY = (bytes([1]) * 32).hex()


def make_vault(directory: str, store: Any = None, environment: Optional[str] = None, usage: Any = None, environments: Any = None, key: str = KEY, **more: Any) -> CliSecrets:
    options: dict[str, Any] = {
        "store": store or JsonFileSecretStore(os.path.join(directory, "secrets.json")),
        "keys": load_secret_keys({"QCLI_SECRETS_KEY": key}, directory, allow_generated=False),
        "logger": Log(),
        "usage": usage if usage is not None else SecretUsageStore(file=False),
        **more,
    }
    if environment:
        options["environment"] = environment
    if environments:
        options["environments"] = environments
    return CliSecrets(**options)


async def code_of(awaitable: Awaitable[Any]) -> str:
    """The ``code`` of the CliSecretError the call raises (fails the test when it raises nothing)."""
    try:
        await awaitable
    except CliSecretError as err:
        return err.code
    pytest.fail("nothing was raised")
