"""Folders of the vault (spec 1b.4): records with a description and rules, kept by the store, listed with counts, deleted when empty, renamed with their secrets and the references to them."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from qodalis_cli.secrets.secret_stores import ConfigStoreSecretStore, JsonFileSecretStore
from qodalis_cli.secrets.secret_usage import SecretUsageStore
from qodalis_cli_server_abstractions import CliSecretPut, CliSecretSetOptions, InMemoryConfigStore

from .secrets_core_helpers import code_of, make_vault


def stores(directory: str):
    shared = InMemoryConfigStore()
    return [lambda: JsonFileSecretStore(os.path.join(directory, "secrets.json")), lambda: ConfigStoreSecretStore(shared)]


class TestTheFoldersOfTheService:
    async def test_an_explicit_folder_is_kept_file_store_settings_store_listed_beside_the_implied_ones_with_its_count_and_survives_a_restart(self, tmp_path):
        for make_store in stores(str(tmp_path)):
            store = make_store()
            s = make_vault(str(tmp_path), store=store)
            await s.start()
            await s.set("prod/db", "prod-db-value-1")
            await s.put_folder("prod", {"description": "Production", "rules": [{"subject": {"kind": "user", "id": "ann"}, "actions": ["read"]}]})
            await s.put_folder("empty/deep", {"description": "Nothing here yet"})
            assert [(f["path"], f["count"], f.get("description"), f.get("explicit")) for f in s.folders()] == [
                ("empty", 0, None, None), ("empty/deep", 0, "Nothing here yet", True), ("prod", 1, "Production", True)]
            s.stop()
            again = make_vault(str(tmp_path), store=make_store() if store.shared is False else store)
            await again.start()
            assert [(f["path"], f.get("description"), f["inherit"]) for f in again.folder_records()] == [("empty/deep", "Nothing here yet", True), ("prod", "Production", True)]
            assert len(again.explain_access("prod/db")["rules"]) == 1
            again.stop()
            path = os.path.join(str(tmp_path), "secrets.json")
            if os.path.exists(path):
                os.remove(path)

    async def test_a_folder_path_is_validated_the_built_in_folders_and_managed_names_take_none(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        for bad in ["", "$settings", "a//b", "a/-/b", "../x", "a b", "config:x"]:
            assert await code_of(s.put_folder(bad, {})) in ("invalid", "managed"), bad
        assert await code_of(s.put_folder("a", {"description": "x" * 501})) == "invalid"
        assert await code_of(s.put_folder("a", {"rules": [{"subject": {"kind": "x", "id": "y"}, "actions": ["read"]}]})) == "invalid"
        s.stop()

    async def test_delete_only_an_empty_folder_one_with_secrets_or_folders_below_is_refused_an_unknown_one_answers_false(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        await s.put_folder("a", {})
        await s.put_folder("a/b", {})
        await s.set("a/b/c", "c-value-111111")
        assert await code_of(s.delete_folder("a")) == "not_empty"
        assert await code_of(s.delete_folder("a/b")) == "not_empty"
        await s.delete("a/b/c")
        assert await code_of(s.delete_folder("a")) == "not_empty"
        assert await s.delete_folder("a/b") is True
        assert await s.delete_folder("a") is True
        assert await s.delete_folder("a") is False
        s.stop()

    async def test_rename_the_secrets_with_versions_environments_rules_expiry_usage_move_under_the_new_path_and_still_open_the_old_names_are_gone(self, tmp_path):
        usage = SecretUsageStore(file=False)
        s = make_vault(str(tmp_path), usage=usage)
        await s.start()
        await s.put("old/db", CliSecretPut(type="login", fields={"username": "ann", "password": "password-one-1"}, expires_at="2030-01-01T00:00:00Z", comment="first"))
        await s.put("old/db", CliSecretPut(fields={"password": "password-two-2"}))
        await s.put("old/db@prod", CliSecretPut(fields={"password": "prod-password-1"}))
        await s.set("old/deep/key", "deep-key-value-1")
        await s.set_rules("old/db", [{"subject": {"kind": "user", "id": "ann"}, "actions": ["read"]}])
        await s.put_folder("old", {"description": "Old things"})
        await s.put_folder("old/deep", {"description": "Deeper", "inherit": False})
        s.use("flow:f-1").get_sync("old/db")
        result = await s.rename_folder("old", "new/place")
        assert result["renamed"] == 3
        assert s.get_sync("old/db", "password") is None
        assert await s.describe("old/db") is None
        assert s.get_sync("new/place/db", "password") == "password-two-2"
        assert s.get_sync("new/place/deep/key") == "deep-key-value-1"
        assert await s.reveal_version("new/place/db", 1, "password") == "password-one-1"
        assert [(v.version, v.comment) for v in (await s.versions("new/place/db"))["items"]] == [(2, None), (1, "first")]
        info = await s.describe("new/place/db")
        assert (info.expires_at, info.environments) == ("2030-01-01T00:00:00.000Z", ["prod"])
        assert "ann" in [r["subject"]["id"] for r in s.explain_access("new/place/db")["rules"]]
        assert usage.consumers("new/place/db")[0]["consumer"] == "flow:f-1"
        assert usage.consumers("old/db") == []
        assert [(f["path"], f.get("description"), f["inherit"]) for f in s.folder_records()] == [("new/place", "Old things", True), ("new/place/deep", "Deeper", False)]
        s.stop()
        # And it is what a restart reads: the records on disk were sealed again under the new names
        again = make_vault(str(tmp_path))
        await again.start()
        assert again.get_sync("new/place/db", "password") == "password-two-2"
        assert await again.reveal_version("new/place/db", 1, "password") == "password-one-1"
        again.stop()

    async def test_rename_refuses_a_target_that_exists_a_target_inside_the_folder_a_name_that_is_not_valid_and_a_folder_with_an_unreadable_secret_nothing_changes(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        await s.set("a/x", "a-x-value-11111")
        await s.set("b/x", "b-x-value-11111")
        assert await code_of(s.rename_folder("a", "b")) == "exists"
        assert await code_of(s.rename_folder("a", "a/inner")) == "invalid"
        assert await code_of(s.rename_folder("a", "bad name")) == "invalid"
        assert await code_of(s.rename_folder("nothing", "else")) == "not_found"
        s.stop()
        # A record sealed under a key the server does not know cannot be moved (its AAD names it)
        store = JsonFileSecretStore(os.path.join(str(tmp_path), "secrets.json"))
        records = await store.list()
        await store.put(replace(next(r for r in records if r.name == "a/x"), kid="ffffffffffffffff"))
        t = make_vault(str(tmp_path))
        await t.start()
        assert await code_of(t.rename_folder("a", "c")) == "unreadable"
        assert (await t.describe("a/x")).readable is False
        assert await t.describe("c/x") is None
        t.stop()

    async def test_rename_rewrites_the_references_of_settings_and_connections_in_the_same_operation_reports_what_it_cannot_rewrite_flows_and_undoes_everything_when_a_rewrite_fails(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        await s.set("prod/db", "prod-db-value-1")
        calls: list[str] = []

        async def rewriter(renames):
            calls.append("rewrite " + ",".join(f"{a}>{b}" for a, b in renames.items()))

            async def undo():
                calls.append("undo rewrite")

            return {"updated": 2, "undo": undo}

        async def scanner(names):
            return [{"kind": "flow", "name": "nightly", "id": "f-1"}] if "prod/db" in names else []

        s.add_rename_rewriter(rewriter)
        s.add_reference_scanner(scanner)
        ok = await s.rename_folder("prod", "live")
        assert ok["renamed"] == 1 and ok["references"] == {"updated": 2} and ok["unrewritten"] == [{"kind": "flow", "name": "nightly", "id": "f-1"}]
        assert calls == ["rewrite prod/db>live/db"]

        async def failing(renames):
            raise RuntimeError("the connections store is down")

        s.add_rename_rewriter(failing)
        with pytest.raises(RuntimeError, match="connections store is down"):
            await s.rename_folder("live", "again")
        assert "undo rewrite" in calls
        assert s.get_sync("live/db") == "prod-db-value-1"
        assert await s.describe("again/db") is None
        s.stop()
        again = make_vault(str(tmp_path))
        await again.start()
        assert again.get_sync("live/db") == "prod-db-value-1"
        assert await again.describe("again/db") is None
        again.stop()
