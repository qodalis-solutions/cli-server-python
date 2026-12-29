"""One reader for the folders another server (or this one) wrote: ``python-written/`` (this server, read back: it guards the generator), and ``dotnet-written/``
(skipped, visibly, until it is copied here).  The assertions are those of Node's ``secrets-parity-read.test.ts``; ``manifest.json`` is the expectation.
Layout: ``server-node/src/__tests__/fixtures/README-parity.md``.  ``test_node_written_files.py`` reads the Node-written set the same way, with more cases."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from qodalis_server.connections import QdConnections, JsonFileConnectionStore
from qodalis_server.secrets.qd_secrets import QdSecrets
from qodalis_server.secrets.secret_key import load_secret_keys
from qodalis_server.secrets.secret_mount_stores import JsonFileSecretMountStore
from qodalis_server.secrets.secret_stores import JsonFileSecretStore
from qodalis_server.secrets.secret_transfer import SecretExportFileError, open_export_file
from qodalis_server.secrets.secret_usage import SecretUsageStore
from qodalis_server.secrets.secrets_transfer import items_of_export

from .test_connections_core import Log

FIXTURES = Path(__file__).parent / "fixtures"
NOW_MS = 1_798_538_400_000  # 2026-12-29T10:00:00Z


def _writers() -> list:
    return [
        pytest.param(w, marks=pytest.mark.skipif(not (FIXTURES / w / "manifest.json").exists(), reason=f"{w}: not there yet (tests/fixtures/{w}/manifest.json)"))
        for w in ("python-written", "3.0.0/python-written", "3.0.0/dotnet-written")
    ]


@pytest.fixture(params=_writers())
def written(request, tmp_path):
    """``(root, manifest, open)``: the fixture folder, its manifest and ``open(sub)`` -> a copy of a sub folder with the vault of the manifest's key."""
    root = FIXTURES / request.param
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))

    def open_(sub: str, instance: str = "py-reader"):
        folder = tmp_path / sub
        shutil.copytree(root / sub, folder)
        keys = load_secret_keys({"QD_SECRETS_KEY": manifest["masterKeyHex"]}, str(folder), allow_generated=False)
        vault = QdSecrets(store=JsonFileSecretStore(os.path.join(folder, "secrets.json")), keys=keys, logger=Log(), now=lambda: NOW_MS, instance_id=instance)
        return str(folder), vault

    return root, manifest, open_


async def test_the_store_every_secret_its_versions_the_environment_value_the_folder_and_its_rules(written):
    _, manifest, open_ = written
    m = manifest["store"]
    _, s = open_("store")
    await s.start()
    try:
        assert sorted(i.name for i in (await s.list())["items"]) == m["names"]
        assert s.get_sync("demo/api-key") == m["apiKey"]
        assert s.get_sync("demo/db", "username") == m["dbUsername"]
        assert s.get_sync("demo/db", "password") == m["dbPassword"]
        assert (await s.describe("demo/db")).version == m["dbVersion"]
        assert await s.reveal_version("demo/db", 1, "password") == m["dbPasswordV1"]
        assert await s.reveal_version("demo/db", 2, "password") == m["dbPasswordV2"]
        assert (await s.describe("demo/db@prod")).version == m["dbProdVersion"]
        assert await s.reveal_version("demo/db@prod", 1, "password") == m["dbProdPassword"]
        assert [f["rules"] for f in s.folder_records() if f["path"] == "demo"] == [m["folderRules"]]
        for name, type_ in (m.get("types") or {}).items():  # optional key: the type of each secret
            assert (await s.describe(name)).type == type_, name
    finally:
        s.stop()


async def test_the_mounts_file_when_the_manifest_names_one(written):
    root, manifest, _ = written
    if not manifest.get("mounts"):
        pytest.skip("the manifest names no mounts file")
    doc = await JsonFileSecretMountStore(str(root / manifest["mounts"]["file"])).load()
    assert sorted(i["id"] for i in doc["items"]) == sorted(manifest["mounts"]["ids"])


async def test_the_export_file_opens_with_the_passphrase_and_holds_the_entries(written):
    root, manifest, _ = written
    # A set written by 3.1.0 names its export ``.qd``; the sets still copied from 3.0.0 (the other servers') have ``.qcli``: the content is the same.
    export = root / "export" / "secrets-export.qd"
    file = (export if export.exists() else root / "export" / "secrets-export.qcli").read_text(encoding="utf-8")
    items = items_of_export(await open_export_file(file, manifest["passphrase"]))["items"]
    assert sorted(f"{i['name']}@{i['environment']}" if i.get("environment") else i["name"] for i in items) == manifest["export"]["names"]
    assert len(items) == manifest["export"]["count"]
    with pytest.raises(SecretExportFileError):
        await open_export_file(file, "not-the-passphrase-123")


@pytest.mark.parametrize("name", ["journal-writing", "journal-deleting"])
async def test_the_rename_journal_is_as_the_manifest_says_and_recovery_completes_as_the_spec_says(written, name):
    root, manifest, open_ = written
    m = manifest[name]
    raw = json.loads((root / name / "secrets.json").read_text(encoding="utf-8"))
    assert sorted(i["name"] for i in raw["items"]) == m["names"]
    assert sorted(f["path"] for f in raw["folders"]) == m["folders"]
    assert json.loads(next(f for f in raw["folders"] if f["path"] == "$rename-journal")["description"])["phase"] == m["phase"]
    _, s = open_(name, "py-b")
    await s.start()
    try:
        names = sorted(i.name for i in (await s.list())["items"])
        assert names == m["recovered"]["names"]
        assert sorted(f["path"] for f in s.folder_records()) == m["recovered"]["folders"]
        assert s.get_sync(names[0]) == m["recovered"]["valueOfFirst"]
    finally:
        s.stop()


async def test_the_connections_store_a_stored_connection_and_the_secret_behind_its_password(written):
    _, manifest, open_ = written
    m = manifest["connections"]
    folder, s = open_("connections")
    await s.start()
    connections = QdConnections(store=JsonFileConnectionStore(os.path.join(folder, "connections.json")), secrets=s, logger=Log(), data_dir=folder)
    await connections.start()
    try:
        resolved = connections.resolve(m["name"])
        assert (resolved.type, resolved.kind) == (m["type"], m["kind"])
        assert resolved.connection_string == m["connectionString"]
        assert resolved.settings == m["settings"]
        assert (await s.describe(m["managedSecret"]["name"])).managed is m["managedSecret"]["managed"]
        assert s.get_sync(m["managedSecret"]["name"]) == m["managedSecret"]["value"]
    finally:
        connections.stop()
        s.stop()


def test_secrets_usage_the_consumers_and_their_counts(written, tmp_path):
    root, manifest, _ = written
    shutil.copy(root / "secrets-usage.json", tmp_path / "secrets-usage.json")
    usage = SecretUsageStore(file=str(tmp_path / "secrets-usage.json"), now=lambda: NOW_MS)
    usage.load()
    try:
        for name, expected in manifest["usage"].items():
            assert [[r["consumer"], r["count"]] for r in usage.consumers(name)] == expected, name
    finally:
        usage.stop()
