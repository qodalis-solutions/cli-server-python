"""External backends through mounts (spec 1b.8): names, states, the cache, writes, the 409s, access rules, and what never reaches a file.

Ported from cli-server-node ``src/__tests__/secrets-mounts.test.ts``."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_access import SecretPerson
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_mount_stores import JsonFileSecretMountStore, MemorySecretMountStore
from qodalis_cli.secrets.secret_mounts import SecretMounts, map_mounted_names
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli.secrets.secret_usage import SecretUsageStore
from qodalis_cli_server_abstractions import CliSecretBackendCapabilities, CliSecretFilter, CliSecretPut, CliSecretSetOptions

from .secrets_mount_helpers import TOKEN, FakeBackend, Log

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8"))
KEY = (bytes([1]) * 32).hex()
DB_PASSWORD = "db-password-from-the-backend"
NOTE = "a note that lives in the backend only"
START = 1798545600000  # 2026-12-29T12:00:00Z


@pytest.mark.parametrize("case", FIXTURE["mountNames"]["cases"], ids=lambda c: json.dumps(c["backend"], ensure_ascii=False)[:60])
def test_fixture_mount_names(case):
    mapped = map_mounted_names(case["mount"], case["backend"])
    assert sorted(({"name": k["name"], "from": k["from"]} for k in mapped["kept"]), key=lambda k: k["name"]) == case["vault"]
    assert sorted(mapped["skipped"]) == sorted(case["skipped"])


class Env:
    def __init__(self, dir: str) -> None:  # noqa: A002
        self.dir = dir
        self.clock = START
        self.backend = FakeBackend()
        self.backend.set("db/password", type="text", value=DB_PASSWORD)
        self.backend.set("app/config", type="keyvalue", fields={"host": "db.internal", "port": "5432", "note": NOTE})
        self.backend.set("web/été", type="text", value="accents")
        self.secrets: CliSecrets = None  # type: ignore[assignment]
        self.mounts: SecretMounts = None  # type: ignore[assignment]
        self.usage: SecretUsageStore = None  # type: ignore[assignment]
        self.sleeps: list[float] = []

    def vault(self, usage: bool = True) -> CliSecrets:
        keys = load_secret_keys({"QCLI_SECRETS_KEY": KEY}, self.dir, allow_generated=False)
        return CliSecrets(store=JsonFileSecretStore(os.path.join(self.dir, "secrets.json")), keys=keys, logger=Log(), usage=self.usage if usage else None, now=lambda: self.clock)

    def new_mounts(self, file: bool = False, backends=None, timeout_ms: int = 500) -> SecretMounts:
        store = JsonFileSecretMountStore(os.path.join(self.dir, "secret-mounts.json")) if file else MemorySecretMountStore()

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            import asyncio

            await asyncio.sleep(3600)

        return SecretMounts(secrets=self.secrets, store=store, backends=backends or (lambda: [self.backend]), logger=Log(), now=lambda: self.clock, timeout_ms=timeout_ms, sleep=sleep)

    async def boot(self, file: bool = False) -> None:
        self.usage = SecretUsageStore(os.path.join(self.dir, "secrets-usage.json"), now=lambda: self.clock)
        self.secrets = self.vault()
        await self.secrets.start()
        self.mounts = self.new_mounts(file)
        await self.mounts.start()

    async def create(self, **extra):
        body = {"id": "prod", "path": "vault/prod", "backend": "fake", "settings": {"address": "https://v.example", "token": TOKEN}}
        body.update(extra)
        return await self.mounts.create(body)

    def stop(self) -> None:
        if self.mounts:
            self.mounts.stop()
        if self.secrets:
            self.secrets.stop()
        if self.usage:
            self.usage.stop()


@pytest.fixture
async def env(tmp_path):
    e = Env(str(tmp_path))
    yield e
    e.stop()


async def code_of(awaitable):
    try:
        await awaitable
    except Exception as err:  # noqa: BLE001
        return getattr(err, "code", type(err).__name__)
    return None


ADMIN = SecretPerson(user_id="u-admin", user_name="root", admin=True)
ANN = SecretPerson(user_id="u-1", user_name="ann", groups=["dev"], admin=False)
NOBODY = SecretPerson(user_id="x", admin=False)


class TestAMountInTheVault:
    async def test_shows_the_backend_secrets_in_lists_folders_describe_and_resolution_with_typed_fields_and_field_references(self, env):
        await env.boot()
        await env.create()
        listed = await env.secrets.list(CliSecretFilter(managed=False))
        assert [i.name for i in listed["items"]] == ["vault/prod/app/config", "vault/prod/db/password", "vault/prod/web/_t_"]
        first = listed["items"][0].to_dict()
        assert (first["type"], first["fields"], first["readable"], first["managed"], first["owner"], first["mount"]) == ("keyvalue", ["host", "port", "note"], True, False, None, "prod")
        assert env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD
        assert env.secrets.resolve_sync("secret://vault/prod/app/config#host") == "db.internal"
        assert env.secrets.get_sync("vault/prod/app/config", "port") == "5432"
        assert (await env.secrets.list(CliSecretFilter(folder="vault/prod/app")))["total"] == 1
        folder = next(f for f in env.secrets.folders() if f["path"] == "vault/prod")
        assert (folder["count"], folder["mount"]) == (3, "prod")
        assert (await env.secrets.list(CliSecretFilter(type="keyvalue")))["total"] == 1
        assert env.secrets.overview()["total"] == 3

    async def test_lists_the_mount_with_its_state_and_an_empty_mount_still_has_its_folder(self, env):
        await env.boot()
        env.backend.items.clear()
        info = await env.create()
        for key, value in {"id": "prod", "path": "vault/prod", "backend": "fake", "state": "ok", "count": 0, "writable": True, "refreshSeconds": 300}.items():
            assert info[key] == value, key
        assert any(f["path"] == "vault/prod" and f["count"] == 0 for f in env.secrets.folders())
        assert [m["id"] for m in env.mounts.list()["items"]] == ["prod"]

    async def test_never_writes_a_backend_value_nor_the_token_to_any_file_of_the_data_folder(self, env):
        await env.boot(file=True)
        await env.create()
        await env.secrets.put("vault/prod/new/one", CliSecretPut(value="written-through-value-1234", by="ann"))
        env.secrets.use("plugin:weather").get_sync("vault/prod/db/password")
        env.usage.flush()
        await env.secrets.rekey()
        await env.mounts.refresh("prod")
        text = ""
        for root, _, files in os.walk(env.dir):
            for f in files:
                text += open(os.path.join(root, f), encoding="utf-8", errors="replace").read() + "\n"
        for secret in (DB_PASSWORD, NOTE, "db.internal", "written-through-value-1234", "accents", TOKEN):
            assert secret not in text, secret
        assert "vault/prod" in text
        assert os.path.exists(os.path.join(env.dir, "secret-mounts.json"))
        assert [i for i in env.secrets.export_items()["items"] if i["name"].startswith("vault/")] == []

    async def test_keeps_the_token_as_a_managed_secret_and_reads_it_from_there(self, env):
        await env.boot()
        await env.create()
        assert env.secrets.describe_sync("mount:prod:token").managed is True
        last = env.backend.connects[-1]
        assert last["token"] == TOKEN and last["address"] == "https://v.example"
        assert TOKEN not in json.dumps(env.mounts.get("prod"))
        assert env.mounts.get("prod")["secrets"]["token"] == {"isSet": True}

    async def test_refreshes_on_demand_a_change_in_the_backend_shows_up_and_fires_the_change_listener(self, env):
        await env.boot()
        await env.create(refreshSeconds=30)
        seen: list[str] = []
        env.secrets.on_change(lambda name, change: seen.append(f"{change}:{name}"))
        env.backend.set("db/password", type="text", value="rotated-in-backend-99", version=2)
        assert env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD
        await env.mounts.refresh("prod")
        assert env.secrets.get_sync("vault/prod/db/password") == "rotated-in-backend-99"
        assert env.secrets.describe_sync("vault/prod/db/password").version == 2
        assert seen == ["set:vault/prod/db/password"]
        del env.backend.items["web/été"]
        await env.mounts.refresh("prod")
        assert env.secrets.describe_sync("vault/prod/web/_t_") is None
        assert "deleted:vault/prod/web/_t_" in seen
        assert env.mounts.get("prod")["lastRefreshAt"] == "2026-12-29T12:00:00.000Z"

    async def test_refresh_runs_on_a_timer_at_the_interval_of_the_mount_at_least_every_30_seconds(self, env):
        await env.boot()
        assert await code_of(env.create(refreshSeconds=5)) == "invalid"
        await env.create(refreshSeconds=45)
        import asyncio

        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert 45 in env.sleeps


class TestTheStatesOfAMountFixture:
    @pytest.mark.parametrize("case", FIXTURE["mountStates"]["cases"], ids=lambda c: c["name"])
    async def test_state(self, env, case):
        await env.boot()
        env.clock = START
        env.backend.fail = "unreachable"
        info = await env.create(refreshSeconds=FIXTURE["mountStates"]["refreshSeconds"], maxStaleSeconds=FIXTURE["mountStates"]["maxStaleSeconds"], deferFirstRefresh=True)
        assert info["state"] == "pending"
        env.mounts.stop()
        for step in case["steps"]:
            env.clock = START + step["at"] * 1000
            if step.get("refresh"):
                env.backend.fail = "unreachable" if step["refresh"] == "fail" else None
                await env.mounts.refresh("prod")
            now = env.mounts.get("prod")
            served = env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD
            described = env.secrets.describe_sync("vault/prod/db/password")
            assert {"state": now["state"], "stale": bool(described and described.stale), "served": served} == step["expect"], json.dumps(step)

    async def test_a_stale_secret_is_marked_and_still_resolves_past_the_hard_maximum_it_is_unreadable_not_removed(self, env):
        await env.boot()
        await env.create(refreshSeconds=30, maxStaleSeconds=120)
        env.backend.fail = "down"
        env.clock += 100_000
        await env.mounts.refresh("prod")
        d = env.secrets.describe_sync("vault/prod/db/password")
        assert d.stale is True and d.readable is True
        assert env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD
        env.clock += 21_000
        d = env.secrets.describe_sync("vault/prod/db/password")
        assert d.stale is True and d.readable is False
        assert env.secrets.get_sync("vault/prod/db/password") is None
        assert env.secrets.resolve_sync("secret://vault/prod/app/config#host") is None

    async def test_at_a_start_without_the_backend_the_secrets_are_unresolved_and_the_mount_is_in_error_with_a_message_that_holds_no_token(self, env):
        await env.boot(file=True)
        await env.create()
        env.mounts.stop()
        env.secrets.stop()
        env.backend.fail = "connection refused"
        env.secrets = env.vault(usage=False)
        await env.secrets.start()
        env.mounts = env.new_mounts(file=True)
        await env.mounts.start()
        m = env.mounts.get("prod")
        assert m["state"] == "error"
        assert "connection refused" in m["lastError"] and TOKEN not in m["lastError"]
        assert env.secrets.get_sync("vault/prod/db/password") is None
        env.backend.fail = None
        await env.mounts.refresh("prod")
        assert env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD

    async def test_a_backend_that_is_not_installed_puts_its_mounts_in_error_until_it_is_then_they_read(self, env):
        await env.boot(file=True)
        await env.create()
        env.mounts.stop()
        installed = {"on": False}
        env.mounts = env.new_mounts(file=True, backends=lambda: [env.backend] if installed["on"] else [])
        await env.mounts.start()
        m = env.mounts.get("prod")
        assert m["state"] == "error" and "not installed" in m["lastError"]
        installed["on"] = True
        await env.mounts.backends_changed()
        assert env.mounts.get("prod")["state"] == "ok"

    async def test_a_call_that_hangs_past_the_timeout_fails_the_refresh(self, env):
        await env.boot()
        env.mounts.stop()
        env.backend.hang = True
        env.mounts = env.new_mounts(timeout_ms=50)
        await env.mounts.start()
        await env.mounts.create({"id": "slow", "path": "slow", "backend": "fake", "settings": {"address": "x", "token": TOKEN}})
        m = env.mounts.get("slow")
        assert m["state"] == "error" and "timed out" in m["lastError"]


class TestTheRulesOfTheVaultApplyToMountedSecrets:
    async def test_folder_rules_hide_deny_and_allow_use_is_counted(self, env):
        await env.boot()
        await env.create()
        await env.secrets.put_folder("vault/prod", {"inherit": False, "rules": [{"subject": {"kind": "group", "id": "dev"}, "actions": ["read"]}]})
        assert env.secrets.permit("vault/prod/db/password", ANN, "read").allowed is True
        assert env.secrets.permit("vault/prod/db/password", ANN, "reveal").allowed is False
        assert env.secrets.permit("vault/prod/db/password", NOBODY, "read").allowed is False
        assert env.secrets.permit("vault/prod/db/password", ADMIN, "reveal").allowed is True
        assert (await env.secrets.for_caller(ANN).list(CliSecretFilter(managed=False)))["total"] == 3
        assert (await env.secrets.for_caller(NOBODY).list(CliSecretFilter(managed=False)))["total"] == 0
        with pytest.raises(Exception, match="may not change"):
            await env.secrets.for_caller(ANN).put("vault/prod/db/password", CliSecretPut(value="x"))
        # plugins and flows are subject to the rules too
        assert env.secrets.use("plugin:weather").get_sync("vault/prod/db/password") is None
        await env.secrets.put_folder("vault/prod", {"inherit": False, "rules": [{"subject": {"kind": "group", "id": "dev"}, "actions": ["read"]}, {"subject": {"kind": "plugin", "id": "weather"}, "actions": ["use"]}]})
        assert env.secrets.use("plugin:weather").get_sync("vault/prod/db/password") == DB_PASSWORD
        used = env.secrets.usage_of("vault/prod/db/password")
        assert used[0]["consumer"] == "plugin:weather" and used[0]["count"] == 1
        assert next(s for s in env.secrets.list_sync() if s.name == "vault/prod/db/password").last_used_at is not None

    async def test_the_expiry_of_a_backend_secret_and_of_a_date_kept_locally_decides_its_status_block_leaves_it_unresolved(self, env):
        await env.boot()
        env.backend.set("db/password", type="text", value=DB_PASSWORD, expires_at="2026-12-01T00:00:00.000Z")
        await env.create()
        d = env.secrets.describe_sync("vault/prod/db/password")
        assert (d.status, d.expires_at) == ("expired", "2026-12-01T00:00:00.000Z")
        assert env.secrets.get_sync("vault/prod/db/password") == DB_PASSWORD
        await env.secrets.put("vault/prod/db/password", CliSecretPut(on_expiry="block"))
        assert env.secrets.get_sync("vault/prod/db/password") is None
        await env.secrets.put("vault/prod/app/config", CliSecretPut(expires_at="2027-01-02T00:00:00.000Z", rotate_every_days=30, description="kept here"))
        d = env.secrets.describe_sync("vault/prod/app/config")
        assert (d.status, d.description, d.rotate_every_days) == ("due_soon", "kept here", 30)
        # the local dates survive a refresh and are not in the backend
        await env.mounts.refresh("prod")
        d = env.secrets.describe_sync("vault/prod/app/config")
        assert (d.expires_at, d.description) == ("2027-01-02T00:00:00.000Z", "kept here")
        assert env.backend.items["app/config"].expires_at is None

    async def test_a_secret_that_disappears_from_the_backend_is_listed_as_missing_until_its_metadata_is_removed(self, env):
        await env.boot()
        await env.create()
        await env.secrets.put("vault/prod/db/password", CliSecretPut(description="the db password", expires_at="2027-06-01T00:00:00.000Z"))
        del env.backend.items["db/password"]
        await env.mounts.refresh("prod")
        d = env.secrets.describe_sync("vault/prod/db/password")
        assert (d.missing, d.readable, d.description) == (True, False, "the db password")
        assert env.secrets.get_sync("vault/prod/db/password") is None
        assert await env.secrets.delete("vault/prod/db/password") is True
        assert env.secrets.describe_sync("vault/prod/db/password") is None


class TestWritesReadOnlyMountsAndThe409s:
    async def test_writes_through_to_a_writable_backend_creates_there_deletes_there_and_the_cache_follows(self, env):
        await env.boot()
        await env.create()
        created = await env.secrets.put("vault/prod/new/thing", CliSecretPut(type="keyvalue", fields={"a": "1", "b": "2"}, by="ann"))
        assert (created.name, created.mount, created.type) == ("vault/prod/new/thing", "prod", "keyvalue")
        assert env.backend.items["new/thing"].type == "keyvalue" and env.backend.items["new/thing"].fields == {"a": "1", "b": "2"}
        await env.secrets.put("vault/prod/new/thing", CliSecretPut(fields={"b": "3"}))
        assert env.backend.items["new/thing"].fields == {"a": "1", "b": "3"}
        assert env.secrets.get_sync("vault/prod/new/thing", "b") == "3"
        assert (await env.secrets.rotate("vault/prod/db/password", {"value": "rotated-by-the-server-1"})).name == "vault/prod/db/password"
        assert env.backend.items["db/password"].value == "rotated-by-the-server-1"
        assert await env.secrets.delete("vault/prod/new/thing") is True
        assert "new/thing" not in env.backend.items
        assert env.secrets.describe_sync("vault/prod/new/thing") is None

    async def test_a_read_only_mount_or_a_backend_that_cannot_write_refuses_content_writes_and_deletes_with_409_mounted_but_keeps_metadata(self, env):
        await env.boot()
        await env.create(readOnly=True)
        with pytest.raises(Exception) as e:
            await env.secrets.put("vault/prod/db/password", CliSecretPut(value="nope"))
        assert e.value.code == "mounted" and "read-only" in str(e.value)
        assert await code_of(env.secrets.delete("vault/prod/db/password")) == "mounted"
        assert await code_of(env.secrets.rotate("vault/prod/db/password", {"value": "nope-nope"})) == "mounted"
        assert [c for c in env.backend.calls if c.startswith("put") or c.startswith("delete")] == []
        described = await env.secrets.put("vault/prod/db/password", CliSecretPut(description="ok to describe"))
        assert described.description == "ok to describe" and described.mount_read_only is True
        env.backend.capabilities = CliSecretBackendCapabilities(write=False, versions=True, list=True)
        await env.mounts.update("prod", {"readOnly": False}, env.mounts.get("prod")["version"])
        assert await code_of(env.secrets.put("vault/prod/db/password", CliSecretPut(value="nope"))) == "mounted"

    async def test_versions_restore_rename_import_and_rules_answer_409_for_a_mounted_path_unless_the_backend_supports_the_operation(self, env):
        await env.boot()
        await env.create()
        await env.secrets.put("vault/prod/db/password", CliSecretPut(value="second-version-123"))
        versions = await env.secrets.versions("vault/prod/db/password")
        assert [(v.version, v.current) for v in versions["items"]] == [(2, True), (1, False)]
        assert versions["items"][0].fields == [] and versions["items"][0].readable is False
        assert await env.secrets.reveal_version("vault/prod/db/password", 1) == "second-version-123"
        assert (await env.secrets.restore("vault/prod/db/password", 1, CliSecretSetOptions(by="ann"))).version >= 2
        assert await code_of(env.secrets.delete_version("vault/prod/db/password", 1)) == "mounted"
        assert await code_of(env.secrets.set_rules("vault/prod/db/password", [], True)) == "mounted"
        assert await code_of(env.secrets.rename_folder("vault/prod/db", "vault/prod/data")) == "mounted"
        assert await code_of(env.secrets.rename_folder("vault", "safe")) == "mounted"
        assert await code_of(env.secrets.put_many([("vault/prod/imported", CliSecretPut(value="abc12345"))])) == "mounted"
        assert await code_of(env.secrets.put("vault/prod/db/password@dev", CliSecretPut(value="abc12345"))) == "mounted"
        env.mounts.stop()
        plain = FakeBackend("plain", versions=False)
        plain.set("a", type="text", value="plain-value-1")
        env.mounts = env.new_mounts(backends=lambda: [plain])
        await env.mounts.start()
        await env.mounts.create({"id": "plainm", "path": "plainm", "backend": "plain", "settings": {"address": "x", "token": TOKEN}})
        assert await code_of(env.secrets.versions("plainm/a")) == "mounted"
        assert await code_of(env.secrets.restore("plainm/a", 1)) == "mounted"


class TestMountConfiguration:
    async def test_refuses_a_mount_inside_a_mount_over_a_mount_around_one_over_builtin_secrets_and_a_bad_path_or_id(self, env):
        await env.boot()
        await env.create()
        other = {"address": "a", "token": "tttttttt"}
        for p in ("vault/prod/inner", "vault/prod", "vault"):
            assert await code_of(env.mounts.create({"id": "x", "path": p, "backend": "fake", "settings": other})) == "overlaps", p
        await env.secrets.put("team/db", CliSecretPut(value="abc12345"))
        assert await code_of(env.mounts.create({"id": "y", "path": "team", "backend": "fake", "settings": other})) == "not_empty"
        for p in ("", "a b", "../x", "a/-/b", "/lead"):
            assert await code_of(env.mounts.create({"id": "z", "path": p, "backend": "fake", "settings": other})) == "invalid", p
        assert await code_of(env.mounts.create({"id": "prod", "path": "other", "backend": "fake", "settings": other})) == "exists"
        assert await code_of(env.mounts.create({"id": "q", "path": "q", "backend": "nope", "settings": {}})) == "invalid"
        with pytest.raises(Exception) as e:
            await env.mounts.create({"id": "q", "path": "q", "backend": "fake", "settings": {"address": "a"}})
        assert e.value.code == "invalid" and list(e.value.fields) == ["token"]

    async def test_update_changes_settings_and_delete_removes_the_mount_its_token_and_its_secrets_from_the_vault(self, env):
        await env.boot(file=True)
        await env.create()
        v = env.mounts.get("prod")["version"]
        upd = await env.mounts.update("prod", {"settings": {"token": "tok-second-0002", "address": "https://v2.example"}, "description": "prod vault"}, v)
        assert (upd["description"], upd["version"]) == ("prod vault", v + 1)
        last = env.backend.connects[-1]
        assert last["token"] == "tok-second-0002" and last["address"] == "https://v2.example"
        assert await code_of(env.mounts.update("prod", {"description": "x"}, v)) == "version_conflict"
        assert await env.mounts.delete("prod") is True
        assert env.secrets.describe_sync("mount:prod:token") is None
        assert env.secrets.describe_sync("vault/prod/db/password") is None
        assert env.mounts.get("prod") is None
        assert json.load(open(os.path.join(env.dir, "secret-mounts.json")))["items"] == []

    async def test_a_shared_secret_can_hold_the_token_secret_ref_it_is_then_in_use(self, env):
        await env.boot()
        await env.secrets.set("shared/vault-token", "tok-shared-0003")
        await env.create(settings={"address": "a", "token": {"secretRef": "shared/vault-token"}})
        assert env.backend.connects[-1]["token"] == "tok-shared-0003"
        uses = env.secrets.usages("shared/vault-token")
        assert uses[0]["kind"] == "mount" and uses[0]["mount"] == "prod"

    async def test_mounts_declared_in_code_are_listed_read_only_in_memory_and_not_stored_they_cannot_be_changed(self, env):
        await env.boot(file=True)
        env.mounts.register_external({"id": "code", "path": "codevault", "backend": "fake", "origin": "code", "settings": {"address": "a", "token": TOKEN}})
        await env.mounts.refresh("code")
        m = env.mounts.get("code")
        assert (m["origin"], m["state"], m["count"]) == ("code", "ok", 3)
        assert env.secrets.get_sync("codevault/db/password") == DB_PASSWORD
        assert await code_of(env.mounts.update("code", {"description": "x"}, 1)) == "read_only_origin"
        assert await code_of(env.mounts.delete("code")) == "read_only_origin"
        assert not os.path.exists(os.path.join(env.dir, "secret-mounts.json"))

    async def test_tests_before_saving_and_after_keeps_no_credential_in_the_message_and_keeps_the_last_test(self, env):
        await env.boot()
        ok = await env.mounts.test({"backend": "fake", "settings": {"address": "https://v.example", "token": TOKEN}})
        assert ok["ok"] is True and ok["serverVersion"] == "1.2.3" and isinstance(ok["latencyMs"], int)
        env.backend.fail = "permission denied"
        bad = await env.mounts.test({"backend": "fake", "settings": {"address": "a", "token": TOKEN}})
        assert bad["ok"] is False and "permission denied" in bad["message"] and TOKEN not in bad["message"]
        env.backend.fail = None
        await env.create()
        env.backend.fail = "sealed"
        after = await env.mounts.test("prod")
        assert after["ok"] is False and TOKEN not in after["message"]
        assert env.mounts.get("prod")["lastTest"]["ok"] is False
        assert await code_of(env.mounts.test({"backend": "fake", "settings": {}})) == "invalid"
