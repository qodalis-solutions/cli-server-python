"""A protected server with a secrets vault in a temporary data folder, for the secrets API, command and settings tests."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server

from .command_helpers import add_users, protect


class AuditStore:
    """Keeps the audit entries of the server; ``failing`` makes it refuse them."""

    def __init__(self) -> None:
        self.entries: list[Any] = []
        self.failing = False

    async def log(self, entry: Any) -> None:
        if self.failing:
            raise RuntimeError("audit store down")
        self.entries.append(entry)

    async def get_entries(self, options: Any = None) -> list[Any]:
        """The entries, newest first."""
        return list(reversed(self.entries))


@contextmanager
def rig(data_dir: str, users: dict[str, list[str]], options: Optional[CliServerOptions] = None, **option_fields: Any) -> Iterator[tuple[Any, TestClient, dict[str, str], AuditStore]]:
    """``with rig(dir, {...}) as (cli, client, tokens, audit)``: the server with the users plugin, the accounts of ``users`` (and ``root``), the app running."""
    opts = options or CliServerOptions(data_dir=data_dir, **option_fields)
    cli = create_cli_server(opts)
    audit = AuditStore()
    cli.builder.set_config_audit_store(audit)
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, users)
        yield cli, client, tokens, audit
