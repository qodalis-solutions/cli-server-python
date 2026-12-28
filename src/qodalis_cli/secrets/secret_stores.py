"""Where the secret records are kept: a JSON file, or the server's settings store (shared by the copies of a server)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliConfigConflictError,
    CliSecretRecord,
    ICliConfigStore,
    ICliSecretStore,
    SecretConflictError,
)


def _check_version(name: str, current: Optional[CliSecretRecord], expected_version: Optional[int]) -> None:
    if expected_version is not None and (current.version if current is not None else 0) != expected_version:
        raise SecretConflictError(name)


class JsonFileSecretStore(ICliSecretStore):
    """Records in a JSON file ``{ "format": 1, "items": [...] }``: read once, rewritten on every change (temporary file, then rename, mode 0600).
    A file that does not parse is moved to ``<file>.corrupt-<time>`` and the store starts empty."""

    shared = False

    def __init__(self, file: str, logger: Any = None) -> None:
        self.file = file
        self._logger = logger
        self._items: Optional[dict[str, CliSecretRecord]] = None

    def _load(self) -> dict[str, CliSecretRecord]:
        if self._items is not None:
            return self._items
        items: dict[str, CliSecretRecord] = {}
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                text = f.read()
            try:
                parsed = json.loads(text) if text.strip() else {}
                if not isinstance(parsed, dict) or ("items" in parsed and not isinstance(parsed["items"], list)):
                    raise ValueError("not a secrets file")
                for raw in parsed.get("items") or []:
                    record = CliSecretRecord.from_json(raw)
                    if record is not None:
                        items[record.name] = record
            except ValueError as err:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z").replace(":", "-").replace(".", "-")
                aside = f"{self.file}.corrupt-{stamp}"
                os.replace(self.file, aside)
                items.clear()
                if self._logger is not None:
                    self._logger.warning(f"secrets file {self.file} is corrupt ({err}); moved to {os.path.basename(aside)}, starting empty")
        self._items = items
        return items

    def _save(self, items: dict[str, CliSecretRecord]) -> None:
        directory = os.path.dirname(os.path.abspath(self.file))
        os.makedirs(directory, exist_ok=True)
        temp = f"{self.file}.{os.getpid()}.tmp"
        text = json.dumps({"format": 1, "items": [r.to_json() for r in items.values()]}, indent=2, ensure_ascii=False) + "\n"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.chmod(temp, 0o600)
        os.replace(temp, self.file)

    async def list(self) -> list[CliSecretRecord]:
        return [CliSecretRecord(**vars(r)) for r in self._load().values()]

    async def get(self, name: str) -> Optional[CliSecretRecord]:
        r = self._load().get(name)
        return CliSecretRecord(**vars(r)) if r is not None else None

    async def put(self, record: CliSecretRecord, expected_version: Optional[int] = None) -> None:
        items = self._load()
        _check_version(record.name, items.get(record.name), expected_version)
        nxt = dict(items)
        nxt[record.name] = CliSecretRecord(**vars(record))
        self._save(nxt)
        self._items = nxt

    async def delete(self, name: str) -> bool:
        items = self._load()
        if name not in items:
            return False
        nxt = dict(items)
        del nxt[name]
        self._save(nxt)
        self._items = nxt
        return True


_PROVIDER = "qcli.secrets"
_SECTION = "items"


class ConfigStoreSecretStore(ICliSecretStore):
    """Records in the server's settings store (provider ``qcli.secrets``, section ``items``, one key per name holding the record's JSON): copies
    of a server sharing the store share the records."""

    shared = True

    def __init__(self, store: ICliConfigStore) -> None:
        self._store = store

    @staticmethod
    def _parse(value: Any) -> Optional[CliSecretRecord]:
        if not isinstance(value, str):
            return None
        try:
            return CliSecretRecord.from_json(json.loads(value))
        except ValueError:
            return None

    async def list(self) -> list[CliSecretRecord]:
        section = await self._store.read(_PROVIDER, _SECTION)
        return [r for r in (self._parse(v) for v in section.values.values()) if r is not None]

    async def get(self, name: str) -> Optional[CliSecretRecord]:
        section = await self._store.read(_PROVIDER, _SECTION)
        return self._parse(section.values.get(name))

    async def put(self, record: CliSecretRecord, expected_version: Optional[int] = None) -> None:
        attempt = 0
        while True:
            section = await self._store.read(_PROVIDER, _SECTION)
            _check_version(record.name, self._parse(section.values.get(record.name)), expected_version)
            try:
                await self._store.write(_PROVIDER, _SECTION, {record.name: json.dumps(record.to_json(), ensure_ascii=False, separators=(",", ":"))}, section.version)
                return
            except CliConfigConflictError:
                # Another copy wrote another name meanwhile: look again (the version check above still guards this name)
                attempt += 1
                if attempt > 5:
                    raise

    async def delete(self, name: str) -> bool:
        attempt = 0
        while True:
            section = await self._store.read(_PROVIDER, _SECTION)
            if name not in section.values:
                return False
            try:
                await self._store.write(_PROVIDER, _SECTION, {name: None}, section.version)
                return True
            except CliConfigConflictError:
                attempt += 1
                if attempt > 5:
                    raise
