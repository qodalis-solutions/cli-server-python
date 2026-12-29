"""Writes the files of ``tests/fixtures/python-written/`` with the Python server (this repository): the Node and .NET servers must read them.

Layout and manifest: ``cli-server-node/src/__tests__/fixtures/README-parity.md`` (same names for all three servers).

    python scripts/generate_python_written.py [output folder]      # default: tests/fixtures/python-written

Everything is written by the real code of this server (the vault, the stores, the export, the connections); only the demo data is fixed: the master key is
32 bytes of 0x07, the export passphrase is ``demo-passphrase-123``, the clock is 2026-12-29T10:00:00Z and every secret value is made up.  The files are
reproducible apart from the nonces of the sealed values (and the key of the demo certificate).  The ``python`` field of the manifest is the commit it was
written at (``git rev-parse --short HEAD``).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "packages" / "abstractions" / "src"))

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from qodalis_cli.connections import CliConnections, JsonFileConnectionStore  # noqa: E402
from qodalis_cli.secrets.cli_secrets import CliSecrets  # noqa: E402
from qodalis_cli.secrets.secret_key import load_secret_keys  # noqa: E402
from qodalis_cli.secrets.secret_mount_stores import JsonFileSecretMountStore  # noqa: E402
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore  # noqa: E402
from qodalis_cli.secrets.secret_transfer import seal_export_file  # noqa: E402
from qodalis_cli.secrets.secret_usage import SecretUsageStore  # noqa: E402
from qodalis_cli_server_abstractions import CliConnectionInput, CliSecretPut, CliSecretSetOptions, ICliSecretStore  # noqa: E402

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "tests" / "fixtures" / "python-written").resolve()
KEY_HEX = (bytes([7]) * 32).hex()
PASSPHRASE = "demo-passphrase-123"
NOW_ISO = "2026-12-29T10:00:00.000Z"
NOW_MS = 1_798_538_400_000


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    warn = error = warning


class Admin:
    """The caller of the export: an administrator (the vault's own view of one)."""


def keys() -> Any:
    return load_secret_keys({"QCLI_SECRETS_KEY": KEY_HEX}, str(OUT), allow_generated=False)


def sub(name: str) -> Path:
    folder = OUT / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def vault(file: Path, store: Optional[ICliSecretStore] = None, instance: Optional[str] = None) -> CliSecrets:
    kwargs: dict[str, Any] = {"instance_id": instance} if instance else {}
    return CliSecrets(store=store or JsonFileSecretStore(str(file)), keys=keys(), logger=Log(), now=lambda: NOW_MS, **kwargs)


class Dying(ICliSecretStore):
    """Works like the file store until it has done ``die_after`` writes, then every write raises, as when the process is gone."""

    shared = False
    folders_supported = True

    def __init__(self, inner: JsonFileSecretStore, die_after: int) -> None:
        self.inner, self.die_after, self.writes = inner, die_after, 0

    def _write(self) -> None:
        self.writes += 1
        if self.writes > self.die_after:
            raise RuntimeError("process died")

    async def list(self) -> Any: return await self.inner.list()
    async def get(self, name: str) -> Any: return await self.inner.get(name)
    async def put(self, record: Any, expected_version: Optional[int] = None) -> None: self._write(); await self.inner.put(record, expected_version)
    async def delete(self, name: str) -> bool: self._write(); return await self.inner.delete(name)
    async def list_folders(self) -> Any: return await self.inner.list_folders()
    async def put_folder(self, folder: Any) -> None: self._write(); await self.inner.put_folder(folder)
    async def delete_folder(self, path: str) -> bool: self._write(); return await self.inner.delete_folder(path)


def demo_certificate() -> tuple[str, str]:
    """A throwaway self-signed certificate and its key (PEM) for the demo secret of that type."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "demo.example.test")])
    start = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(start).not_valid_after(start + datetime.timedelta(days=3650)).sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode("ascii")
    return pem, private


def commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short=8", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return "HEAD"


async def main() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    manifest: dict[str, Any] = {"python": os.environ.get("QCLI_FIXTURE_COMMIT") or commit(), "masterKeyHex": KEY_HEX, "passphrase": PASSPHRASE}

    # 1. A store: every type of secret, a login with two versions, an environment record, a folder with rules
    folder = sub("store")
    s = vault(folder / "secrets.json")
    await s.start()
    await s.set("demo/api-key", "api-demo-1", CliSecretSetOptions(description="The demo API key"))
    await s.put("demo/db", CliSecretPut(type="login", fields={"username": "app-demo", "password": "pw-demo-1"}, description="The demo database", by="demo"))
    await s.put("demo/db", CliSecretPut(fields={"password": "pw-demo-2"}, by="demo"))
    await s.put("demo/db@prod", CliSecretPut(fields={"username": "app-prod", "password": "pw-prod-1"}, by="demo"))
    await s.put("demo/settings", CliSecretPut(type="json", fields={"$": {"region": "eu", "retries": 3}}, by="demo"))
    await s.put("demo/flags", CliSecretPut(type="keyvalue", fields={"MODE": "demo", "LEVEL": "1"}, by="demo"))
    pem, private = demo_certificate()
    await s.put("demo/tls", CliSecretPut(type="certificate", fields={"certificate": pem, "privateKey": private}, by="demo"))
    await s.put("demo/attachment", CliSecretPut(type="file", fields={"content": base64.b64encode(b"demo file").decode("ascii"), "fileName": "demo.txt", "contentType": "text/plain"}, by="demo"))
    await s.put_folder("demo", {"description": "The demo folder", "rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}], "inherit": True})
    infos = (await s.list())["items"]
    manifest["store"] = {
        "names": sorted(i.name for i in infos),
        "apiKey": s.get_sync("demo/api-key"),
        "dbUsername": s.get_sync("demo/db", "username"),
        "dbPassword": s.get_sync("demo/db", "password"),
        "dbVersion": (await s.describe("demo/db")).version,
        "dbPasswordV1": await s.reveal_version("demo/db", 1, "password"),
        "dbPasswordV2": await s.reveal_version("demo/db", 2, "password"),
        "dbProdVersion": (await s.describe("demo/db@prod")).version,
        "dbProdPassword": await s.reveal_version("demo/db@prod", 1, "password"),
        "folderRules": next(f["rules"] for f in s.folder_records() if f["path"] == "demo"),
        "types": {i.name: i.type for i in sorted(infos, key=lambda i: i.name)},
    }

    # 2. The export file of that store, with the history, sealed with the passphrase
    exported = s.export_items(history=True)
    plain = json.dumps({"format": 1, "exportedAt": NOW_ISO, "items": exported["items"]})
    sub("export")
    (OUT / "export" / "secrets-export.qcli").write_text(await seal_export_file(plain, PASSPHRASE), encoding="utf-8")
    manifest["export"] = {"names": sorted(f"{i['name']}@{i['environment']}" if i.get("environment") else i["name"] for i in exported["items"]), "count": len(exported["items"])}
    s.stop()

    # 3. A folder rename cut in the phase `writing` and one cut in the phase `deleting`
    for name, phase in (("journal-writing", "writing"), ("journal-deleting", "deleting")):
        folder = sub(name)
        file = folder / "secrets.json"
        seed = vault(file, instance="py-a")
        await seed.start()
        await seed.set("old/a", "value-of-a-demo-1")
        await seed.set("old/b", "value-of-b-demo-1")
        await seed.put_folder("old", {"description": "the old folder"})
        seed.stop()
        seed_bytes = file.read_bytes()
        # the cuts that leave the phase: `writing` is taken as late as possible (the new copies are written), `deleting` as early as possible (nothing removed yet)
        cuts: list[tuple[int, bytes]] = []
        for die_after in range(1, 30):
            file.write_bytes(seed_bytes)
            dying = vault(file, Dying(JsonFileSecretStore(str(file)), die_after), instance="py-a")
            await dying.start()
            try:
                await dying.rename_folder("old", "new")
            except Exception:
                pass
            dying.stop()
            journal = next((f for f in json.loads(file.read_text(encoding="utf-8")).get("folders", []) if f["path"] == "$rename-journal"), None)
            if journal is not None and json.loads(journal["description"])["phase"] == phase:
                cuts.append((die_after, file.read_bytes()))
        assert cuts, f"no cut of the rename leaves the phase {phase}"
        file.write_bytes((cuts[-1] if phase == "writing" else cuts[0])[1])
        raw = json.loads(file.read_text(encoding="utf-8"))
        manifest[name] = {
            "phase": phase,
            "names": sorted(i["name"] for i in raw["items"]),
            "folders": sorted(f["path"] for f in raw["folders"]),
        }
        # what this server ends as when it starts on that file
        copy = folder.parent / f"{name}-recovered-by-python"
        copy.mkdir()
        shutil.copy(file, copy / "secrets.json")
        recovered = vault(copy / "secrets.json", instance="py-b")
        await recovered.start()
        names = sorted(i.name for i in (await recovered.list())["items"])
        manifest[name]["recovered"] = {"names": names, "folders": sorted(f["path"] for f in recovered.folder_records()), "valueOfFirst": recovered.get_sync(names[0])}
        recovered.stop()
        shutil.rmtree(copy)

    # 4. A stored connection with a managed secret field (its password)
    folder = sub("connections")
    s = vault(folder / "secrets.json")
    await s.start()
    connections = CliConnections(store=JsonFileConnectionStore(str(folder / "connections.json")), secrets=s, logger=Log(), data_dir=str(folder))
    await connections.start()
    await connections.create(CliConnectionInput(
        name="main-db", type="postgres", description="The demo database",
        settings={"host": "db.demo.local", "port": 5432, "database": "app", "username": "app_user", "password": "pw-demo-conn-1"},
    ))
    resolved = connections.resolve("main-db")
    manifest["connections"] = {
        "name": "main-db", "type": resolved.type, "kind": resolved.kind, "connectionString": resolved.connection_string, "settings": resolved.settings,
        "managedSecret": {"name": "connection:main-db:password", "managed": (await s.describe("connection:main-db:password")).managed, "value": s.get_sync("connection:main-db:password")},
    }
    connections.stop()
    s.stop()

    # 5. The counters of the use of two secrets
    usage = SecretUsageStore(file=str(OUT / "secrets-usage.json"), now=lambda: NOW_MS)
    usage.load()
    for name, consumer in (("demo/api-key", "flow:nightly"), ("demo/api-key", "flow:nightly"), ("demo/api-key", "setting:weather/api/apiKey"), ("demo/db", "connection:main-db")):
        usage.record(name, consumer)
    usage.stop()
    manifest["usage"] = {n: [[r["consumer"], r["count"]] for r in usage.consumers(n)] for n in ("demo/api-key", "demo/db")}

    # 6. The mounts file (optional): a HashiCorp mount record, through the mount store of this server
    sub("mounts")
    mounts = JsonFileSecretMountStore(str(OUT / "mounts" / "mounts.json"))
    await mounts.put_item({
        "id": "vault-demo", "path": "vault", "backend": "hashicorp", "description": "The demo HashiCorp Vault",
        "settings": {"address": "https://vault.demo.local:8200", "mount": "secret"}, "secrets": {},
        "refreshSeconds": 300, "maxStaleSeconds": 3600, "readOnly": True, "version": 1, "createdAt": NOW_ISO, "updatedAt": NOW_ISO,
    }, 0)
    manifest["mounts"] = {"file": "mounts/mounts.json", "ids": ["vault-demo"]}

    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
    os._exit(0)
