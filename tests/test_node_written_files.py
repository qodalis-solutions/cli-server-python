"""Files written by the Node server (``tests/fixtures/node-written/``, see its README) are read here: a secrets store, an export file, the journals of a folder
rename cut in each phase, a connections file with its managed secret and the counters of use.  ``manifest.json`` holds what Node itself read back from them."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest

from qodalis_server.connections import QdConnections, JsonFileConnectionStore
from qodalis_server.secrets.qd_secrets import QdSecrets
from qodalis_server.secrets.secret_access import SecretPerson
from qodalis_server.secrets.secret_key import load_secret_keys
from qodalis_server.secrets.secret_stores import JsonFileSecretStore
from qodalis_server.secrets.secret_transfer import open_export_file
from qodalis_server.secrets.secret_usage import SecretUsageStore

from qodalis_server_abstractions import QdSecretPut

from .test_connections_core import Log

FIXTURES = Path(__file__).parent / "fixtures" / "3.0.0" / "node-written"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
NOW_MS = 1_798_538_400_000  # 2026-12-29T10:00:00Z, the clock of the script


def copy_of(name: str, tmp_path: Path) -> str:
    """A copy of one folder of the fixtures: the files are never written in place."""
    target = tmp_path / name
    shutil.copytree(FIXTURES / name, target)
    return str(target)


def vault(folder: str, instance: str = "py-b") -> QdSecrets:
    keys = load_secret_keys({"QD_SECRETS_KEY": MANIFEST["masterKeyHex"]}, folder, allow_generated=False)
    return QdSecrets(store=JsonFileSecretStore(os.path.join(folder, "secrets.json")), keys=keys, logger=Log(), now=lambda: NOW_MS, instance_id=instance)


class TestAStoreWrittenByNode:
    async def test_the_values_the_versions_the_environment_record_and_the_folder_rules_are_read(self, tmp_path):
        expected = MANIFEST["store"]
        s = vault(copy_of("store", tmp_path))
        await s.start()
        assert sorted(i.name for i in (await s.list())["items"]) == expected["names"]
        assert s.get_sync("demo/api-key") == expected["apiKey"] == "api-demo-1"
        assert s.get_sync("demo/db", "username") == expected["dbUsername"]
        assert s.get_sync("demo/db", "password") == expected["dbPassword"] == "pw-demo-2"
        assert (await s.describe("demo/db")).version == expected["dbVersion"] == 2
        assert await s.reveal_version("demo/db", 1, "password") == expected["dbPasswordV1"] == "pw-demo-1"
        assert await s.reveal_version("demo/db", 2, "password") == expected["dbPasswordV2"]
        env = await s.describe("demo/db@prod")
        assert (env.environment, env.version) == ("prod", expected["dbProdVersion"])
        assert await s.reveal_version("demo/db@prod", 1, "password") == expected["dbProdPassword"] == "pw-prod-1"
        assert [f["rules"] for f in s.folder_records() if f["path"] == "demo"] == [expected["folderRules"]]
        assert (await s.describe("demo/api-key")).description == "The demo API key"
        s.stop()

    async def test_a_value_written_here_next_to_them_is_read_back_and_the_records_of_node_stay_readable(self, tmp_path):
        folder = copy_of("store", tmp_path)
        s = vault(folder)
        await s.start()
        await s.set("demo/other", "other-demo-1")
        await s.put("demo/db", QdSecretPut(fields={"password": "pw-demo-3"}, by="py"))
        s.stop()
        again = vault(folder)
        await again.start()
        assert again.get_sync("demo/other") == "other-demo-1"
        assert (await again.describe("demo/db")).version == 3
        assert [await again.reveal_version("demo/db", v, "password") for v in (1, 2, 3)] == ["pw-demo-1", "pw-demo-2", "pw-demo-3"]
        assert again.get_sync("demo/api-key") == "api-demo-1"
        again.stop()


class TestAnExportWrittenByNode:
    async def test_opens_with_its_passphrase_and_holds_the_secrets_the_environment_record_and_the_history(self, tmp_path):
        file = (FIXTURES / "export" / "secrets-export.qcli").read_text(encoding="utf-8")
        doc = json.loads(await open_export_file(file, MANIFEST["passphrase"]))
        assert doc["format"] == 1
        names = sorted(f"{i['name']}@{i['environment']}" if i.get("environment") else i["name"] for i in doc["items"])
        assert names == MANIFEST["export"]["names"]
        db = next(i for i in doc["items"] if i["name"] == "demo/db" and not i.get("environment"))
        assert db["type"] == "login" and db["fields"]["password"] == "pw-demo-2"
        assert any("pw-demo-1" in json.dumps(h) for h in db.get("history", [])), "the older version travels with the file"

    async def test_restores_into_an_empty_vault_here_with_the_versions(self, tmp_path):
        from qodalis_server.secrets.secrets_transfer import apply_transfer, build_restore, items_of_export

        file = (FIXTURES / "export" / "secrets-export.qcli").read_text(encoding="utf-8")
        items = items_of_export(await open_export_file(file, MANIFEST["passphrase"]))["items"]
        folder = tmp_path / "target"
        folder.mkdir()
        s = vault(str(folder))
        await s.start()
        view = s.for_caller(SecretPerson(admin=True))
        plan = await build_restore(view, items, "py")
        result = await apply_transfer(view, plan, None)
        assert result["created"] == 3 and result["updated"] == 0
        assert s.get_sync("demo/db", "password") == "pw-demo-2"
        assert s.get_sync("demo/api-key") == "api-demo-1"
        assert await s.reveal_version("demo/db@prod", 1, "password") == "pw-prod-1"
        s.stop()

    async def test_a_wrong_passphrase_is_refused(self):
        from qodalis_server.secrets.secret_transfer import SecretExportFileError

        file = (FIXTURES / "export" / "secrets-export.qcli").read_text(encoding="utf-8")
        with pytest.raises(SecretExportFileError):
            await open_export_file(file, "not-the-demo-passphrase")


class TestARenameJournalWrittenByNode:
    @pytest.mark.parametrize("name,phase", [("journal-writing", "writing"), ("journal-deleting", "deleting")])
    async def test_the_files_are_what_the_manifest_says_before_they_are_opened(self, name, phase):
        raw = json.loads((FIXTURES / name / "secrets.json").read_text(encoding="utf-8"))
        journal = next(f for f in raw["folders"] if f["path"] == "$rename-journal")
        assert json.loads(journal["description"])["phase"] == phase == MANIFEST[name]["phase"]
        assert sorted(i["name"] for i in raw["items"]) == MANIFEST[name]["names"]

    @pytest.mark.parametrize("name", ["journal-writing", "journal-deleting"])
    async def test_starting_on_it_recovers_to_the_end_state_node_recovers_to(self, name, tmp_path):
        expected = MANIFEST[name]["recovered"]
        folder = copy_of(name, tmp_path)
        s = vault(folder)
        await s.start()
        names = sorted(i.name for i in (await s.list())["items"])
        assert names == expected["names"]
        assert sorted(f["path"] for f in s.folder_records()) == expected["folders"]
        assert s.get_sync(names[0]) == expected["valueOfFirst"]
        s.stop()
        # the journal is gone from the file, and a second start finds nothing to recover
        raw = json.loads(Path(folder, "secrets.json").read_text(encoding="utf-8"))
        assert all(f["path"] != "$rename-journal" for f in raw.get("folders", []))
        assert sorted(i["name"] for i in raw["items"]) == expected["names"]

    async def test_a_journal_completed_here_makes_the_references_follow_the_new_names(self, tmp_path):
        s = vault(copy_of("journal-deleting", tmp_path))
        await s.start()
        # the rewriters registered after the start see the renames of a completed rename (as Node's pendingRenames)
        seen: dict[str, str] = {}

        async def rewriter(renames):
            seen.update(renames)
            return {"updated": 0}

        s.add_rename_rewriter(rewriter)
        await asyncio.sleep(0.01)
        assert seen == {"old/a": "new/a", "old/b": "new/b"}
        s.stop()


class TestAConnectionWrittenByNode:
    async def test_resolves_with_the_password_of_its_managed_secret(self, tmp_path):
        expected = MANIFEST["connections"]
        folder = copy_of("connections", tmp_path)
        s = vault(folder)
        await s.start()
        connections = QdConnections(store=JsonFileConnectionStore(os.path.join(folder, "connections.json")), secrets=s, logger=Log(), data_dir=folder)
        await connections.start()
        record = connections.get("main-db")
        assert (record.type, record.description) == ("postgres", "The demo database")
        assert "pw-demo-conn-1" not in json.dumps(record.to_json())
        resolved = connections.resolve("main-db")
        assert (resolved.type, resolved.kind) == (expected["type"], expected["kind"])
        assert resolved.connection_string == expected["connectionString"] == "postgres://app_user:pw-demo-conn-1@db.demo.local:5432/app"
        assert resolved.settings == expected["settings"]
        assert expected["managedSecret"]["managed"] is True
        info = await s.describe(expected["managedSecret"]["name"])
        assert info.managed is True and s.get_sync(expected["managedSecret"]["name"]) == expected["managedSecret"]["value"]
        # the default of its kind is the one Node chose
        assert connections.resolve(kind="sql").name == "main-db"
        connections.stop()
        s.stop()


class TestUsageCountersWrittenByNode:
    def test_are_loaded_with_their_consumers_and_counts(self):
        usage = SecretUsageStore(file=str(FIXTURES / "secrets-usage.json"), now=lambda: NOW_MS)
        usage.load()
        for name, rows in MANIFEST["usage"].items():
            assert [[r["consumer"], r["count"]] for r in usage.consumers(name)] == rows
        first = usage.consumers("demo/api-key")[0]
        assert first["firstUsedAt"] == "2026-12-29T10:00:00.000Z"
        assert sum(r["count"] for r in usage.consumers("demo/api-key")) == 3
