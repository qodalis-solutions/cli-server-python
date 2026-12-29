"""Security review: the reveal and export commands take the limits and the audit of their routes; the options they read are declared (findings 4, 10f,
10g).  Ported from cli-server-node ``src/__tests__/secrets-review-commands.test.ts``."""

from __future__ import annotations

import os
from contextlib import contextmanager

from qodalis_cli import CliServerOptions

from .command_helpers import run_command, sub_permissions
from .secrets_helpers import rig


@contextmanager
def server(tmp_path):
    data_dir = str(tmp_path)
    opts = CliServerOptions(data_dir=data_dir, secrets={"reveal_rate_limit": {"max": 2, "window_ms": 60_000}})
    with rig(data_dir, {"admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"]}, opts) as (cli, client, tokens, audit):
        client.portal.call(lambda: cli.builder.secrets.set("app/key", "the-secret-value-12"))
        os.makedirs(os.path.join(data_dir, "secrets-input"), exist_ok=True)
        with open(os.path.join(data_dir, "secrets-input", "pass.txt"), "w", encoding="utf-8") as f:
            f.write("a-long-passphrase-123\n")
        yield cli, client, tokens, audit, data_dir


class TestTheRevealCommand:
    def test_takes_a_slot_of_the_reveal_limit_that_the_routes_share(self, tmp_path):
        with server(tmp_path) as (cli, client, tokens, audit, _):
            reveal = lambda: run_command(client, cli, "secrets reveal app/key --reason testing", tokens["admin"])  # noqa: E731
            assert reveal().exit_code == 0
            assert reveal().exit_code == 0
            third = reveal()
            assert third.exit_code == 1
            assert "too many reveals" in third.text

    def test_prints_no_value_when_the_reveal_cannot_be_audited(self, tmp_path):
        with server(tmp_path) as (cli, client, tokens, audit, _):
            audit.failing = True
            res = run_command(client, cli, "secrets reveal app/key --reason testing", tokens["admin"])
            assert res.exit_code == 1
            assert "the-secret-value-12" not in res.text
            assert "could not be audited" in res.text


class TestTheExportCommand:
    def test_writes_no_file_when_the_export_cannot_be_audited(self, tmp_path):
        with server(tmp_path) as (cli, client, tokens, audit, data_dir):
            audit.failing = True
            res = run_command(client, cli, "secrets export --passphrase-file pass.txt", tokens["admin"])
            assert res.exit_code == 1
            assert "could not be audited" in res.text
            assert [f for f in os.listdir(os.path.join(data_dir, "secrets-input")) if f.endswith(".qcli")] == []


class TestDeclaredOptions:
    def test_access_declares_env_rules_refuses_one_like_its_route(self, tmp_path):
        with server(tmp_path) as (cli, client, tokens, audit, _):
            declared = lambda name: [p.name for p in next(x for x in cli.registry.find_processor("secrets").processors if x.command == name).parameters]  # noqa: E731
            assert "env" in declared("access")
            assert "env" not in declared("rules")
            res = run_command(client, cli, "secrets rules app/key --env prod", tokens["admin"])
            assert res.exit_code == 1
            assert "rules belong to the secret" in res.text
            assert sub_permissions(cli, "secrets")
