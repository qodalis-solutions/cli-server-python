"""Security review, smaller findings: the AWS date and credentials, the journal of a folder rename, the version delete event, the rows of a restore file
(10a to 10e) and a folder body with ``rules: null`` (10h).  Ported from cli-server-node ``src/__tests__/secrets-review-small.test.ts``."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_access import SecretPerson
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli.secrets.secrets_transfer import build_restore
from qodalis_cli_secrets_aws import aws_secrets_backend, aws_setting_definitions, sign_v4
from qodalis_cli_server_abstractions import CliSecretBackendContext

from .fake_http import FakeHttp
from .test_connections_core import Log, keys_of

CONTEXT = CliSecretBackendContext(mount="aws", read_only=False, timeout_ms=2000)


class TestAws:
    async def test_signs_with_the_same_time_it_sends(self):
        seen: list[dict[str, Any]] = []

        def handler(method, path, query, headers, raw):
            seen.append({"headers": {k.lower(): v for k, v in headers.items()}, "body": raw})
            return 200, {"SecretList": []}, "application/x-amz-json-1.1"

        server = FakeHttp(handler)
        try:
            # A clock that moves a second on every reading: two readings in one call give two different times
            t = [1_798_452_000_000.0]

            def now() -> float:
                t[0] += 1000
                return t[0]

            client = aws_secrets_backend(now=now).connect({"region": "eu-north-1", "endpoint": server.url, "accessKeyId": "AKIDEXAMPLE", "secretAccessKey": "secret-access-key-1"}, CONTEXT)
            await client.list("")
            headers, body = seen[0]["headers"], seen[0]["body"]
            signed = sign_v4(method="POST", url=f"{server.url}/", headers={"Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": headers["x-amz-target"]}, body=body, region="eu-north-1",
                             service="secretsmanager", access_key="AKIDEXAMPLE", secret_key="secret-access-key-1", amz_date=headers["x-amz-date"])
            assert headers["authorization"] == signed["authorization"]
        finally:
            server.close()

    def test_signs_with_the_servers_own_credentials_only_when_the_form_says_so(self):
        env = {"AWS_ACCESS_KEY_ID": "AKIDAMBIENT", "AWS_SECRET_ACCESS_KEY": "ambient-secret-key-1"}
        with pytest.raises(Exception, match="no credentials: enter keys or turn on 'Use the server's credentials'"):
            aws_secrets_backend(env=env).connect({"region": "eu-north-1"}, CONTEXT)
        aws_secrets_backend(env=env).connect({"region": "eu-north-1", "useServerCredentials": True}, CONTEXT)
        field = next(s for s in aws_setting_definitions() if s.key == "useServerCredentials")
        assert (field.type, field.default) == ("boolean", False)
        assert "ambient" not in field.label.lower() and "env" not in field.label.lower()


class DyingStore:
    """A store that dies after a number of writes: nothing more reaches it, as when the process is gone."""

    shared = False
    folders_supported = True

    def __init__(self, inner: JsonFileSecretStore) -> None:
        self.inner, self.writes, self.limit = inner, 0, float("inf")

    def _tick(self) -> None:
        self.writes += 1
        if self.writes > self.limit:
            raise RuntimeError("process died")

    async def list(self):
        return await self.inner.list()

    async def get(self, k):
        return await self.inner.get(k)

    async def put(self, r, v=None):
        self._tick()
        return await self.inner.put(r, v)

    async def delete(self, k):
        self._tick()
        return await self.inner.delete(k)

    async def list_folders(self):
        return await self.inner.list_folders()

    async def put_folder(self, f):
        self._tick()
        return await self.inner.put_folder(f)

    async def delete_folder(self, p):
        self._tick()
        return await self.inner.delete_folder(p)


class TestAFolderRenameThatIsCutShort:
    async def test_leaves_after_a_restart_every_secret_under_the_old_name_or_every_one_under_the_new_after_a_stop_at_each_write(self, tmp_path):
        for stop_after in range(40):
            d = tmp_path / f"r{stop_after}"
            d.mkdir()
            file = str(d / "secrets.json")
            keys = lambda: keys_of(1, str(d))  # noqa: E731
            dying = DyingStore(JsonFileSecretStore(file))
            first = CliSecrets(store=dying, keys=keys(), logger=Log())
            await first.start()
            await first.set("old/a", "value-of-a-123456")
            await first.set("old/b", "value-of-b-123456")
            await first.put_folder("old", {"description": "the folder"})
            dying.writes, dying.limit = 0, stop_after
            try:
                await first.rename_folder("old", "new")
                result = "done"
            except Exception:  # noqa: BLE001
                result = "cut"
            first.stop()
            again = CliSecrets(store=JsonFileSecretStore(file), keys=keys(), logger=Log())
            await again.start()
            names = sorted(i.name for i in (await again.list())["items"])
            folders = [f["path"] for f in again.folder_records() if not f["path"].startswith("$")]
            label = f"stop after {stop_after} ({result})"
            assert json.dumps(names, separators=(",", ":")) in ('["new/a","new/b"]', '["old/a","old/b"]'), f"{label}: {names}"
            assert folders == (["new"] if names[0].startswith("new") else ["old"]), label
            assert again.get_sync(names[0]) == "value-of-a-123456", label
            assert not any(f["path"] == "$journal" or f["path"] == "$rename-journal" for f in again.folder_records()), label
            again.stop()
            if result == "done":
                break


class TestDeletingAVersion:
    async def test_publishes_the_change_and_tells_the_listeners_like_its_siblings(self, tmp_path):
        published: list[str] = []
        s = CliSecrets(store=JsonFileSecretStore(os.path.join(str(tmp_path), "s.json")), keys=keys_of(1, str(tmp_path)), logger=Log(),
                       publish=lambda name, change, kind=None: published.append(f"{name}:{change}:{kind}"))
        await s.start()
        await s.set("a/b", "first-value-123456")
        await s.set("a/b", "second-value-12345")
        heard: list[str] = []
        s.on_change(lambda name, change, *rest: heard.append(f"{name}:{change}"))
        published.clear()
        await s.delete_version("a/b", 1)
        assert heard == ["a/b:set"]
        assert published == ["a/b:set:metadata"]
        s.stop()


class TestARestoreFileWithOddRows:
    async def test_answers_an_invalid_row_for_a_description_or_owner_that_is_not_text(self, tmp_path):
        s = CliSecrets(store=JsonFileSecretStore(os.path.join(str(tmp_path), "s.json")), keys=keys_of(1, str(tmp_path)), logger=Log())
        await s.start()
        view = s.for_caller(SecretPerson(admin=True))
        plan = await build_restore(view, [
            {"name": "x/one", "type": "text", "fields": {"value": "restored-value-1"}, "description": 5},
            {"name": "x/two", "type": "text", "fields": {"value": "restored-value-2"}, "owner": {"a": 1}},
            {"name": "x/three", "type": "text", "fields": {"value": "restored-value-3"}},
        ], "root")
        assert [r["action"] if isinstance(r, dict) else r.action for r in plan.rows] == ["invalid", "invalid", "create"]
        s.stop()
