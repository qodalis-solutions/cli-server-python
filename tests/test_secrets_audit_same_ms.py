"""What a write did decides its audit entry, never a comparison of timestamps: writes in one millisecond are all audited."""

from __future__ import annotations

import asyncio

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import CliSecretPut

from .command_helpers import V1
from .secrets_helpers import rig


class Log:
    def debug(self, *a) -> None: ...

    info = warning = error = debug


def test_put_with_change_says_created_value_metadata_both_and_none_from_what_happened_with_a_fixed_clock(tmp_path):
    async def go():
        s = CliSecrets(
            store=JsonFileSecretStore(str(tmp_path / "s.json")), keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([3]) * 32).hex()}, str(tmp_path), allow_generated=False),
            logger=Log(), now=lambda: 1_800_000_000_000,
        )
        await s.start()

        async def change(**kw):
            return (await s.put_with_change("a", CliSecretPut(**kw)))[1]

        assert await change(value="first-value-123") == "created"
        assert await change(description="one") == "metadata"
        assert await change(description="two") == "metadata"
        assert await change(description="two") == "none"
        assert await change(value="second-value-12") == "value"
        assert await change(value="third-value-123", description="three") == "both"
        assert await change(value="third-value-123") == "none"
        s.stop()

    asyncio.run(go())


def test_the_put_route_audits_every_update_although_the_clock_does_not_move(tmp_path, monkeypatch):
    import time as _time

    fixed = _time.time()
    with rig(str(tmp_path), {"writer": ["secrets:read", "secrets:write", "commands:execute"]}) as (cli, c, t, audit):
        monkeypatch.setattr(_time, "time", lambda: fixed)
        h = {"Authorization": f"Bearer {t['writer']}"}

        def put(body):
            return c.put(f"{V1}/secrets/a", headers=h, json=body)

        assert put({"value": "first-value-123"}).status_code == 201
        assert put({"description": "one"}).status_code == 200
        assert put({"description": "two"}).status_code == 200
        assert put({"description": "two"}).status_code == 200
        # A change of a date is a change of metadata as well, whatever the clock says
        assert put({"expiresAt": "2027-01-01T00:00:00Z"}).status_code == 200
        assert put({"value": "second-value-12"}).status_code == 200
        monkeypatch.undo()
        assert [e.event for e in audit.entries if e.event.startswith("secrets.")] == ["secrets.create", "secrets.update", "secrets.update", "secrets.update", "secrets.set"]
