"""Source records in the server's settings store (provider ``qcli.data-sources``, section ``items``): one key ``item.<name>`` per record holding its JSON.
Copies of a server sharing the store share the records."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import CliConfigConflictError, ICliConfigStore
from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceRecord, DataExplorerSourceStore

from .store import check_source_version, stored_source_of

PROVIDER = "qcli.data-sources"
SECTION = "items"
ITEM_PREFIX = "item."


class ConfigStoreDataExplorerSourceStore(DataExplorerSourceStore):
    shared = True

    def __init__(self, store: ICliConfigStore) -> None:
        self._store = store

    @staticmethod
    def _parse(value: Any) -> Optional[DataExplorerSourceRecord]:
        if not isinstance(value, str):
            return None
        try:
            return stored_source_of(json.loads(value))
        except ValueError:
            return None

    async def list(self) -> list[DataExplorerSourceRecord]:
        section = await self._store.read(PROVIDER, SECTION)
        return [r for key, value in section.values.items() if key.startswith(ITEM_PREFIX) and (r := self._parse(value)) is not None]

    async def get(self, name: str) -> Optional[DataExplorerSourceRecord]:
        section = await self._store.read(PROVIDER, SECTION)
        return self._parse(section.values.get(f"{ITEM_PREFIX}{name}"))

    async def _change(self, build: Callable[[dict[str, Any]], Optional[dict[str, Optional[str]]]]) -> bool:
        attempt = 0
        while True:
            section = await self._store.read(PROVIDER, SECTION)
            changes = build(section.values)
            if changes is None:
                return False
            try:
                await self._store.write(PROVIDER, SECTION, changes, section.version)
                return True
            except CliConfigConflictError:
                # Another copy wrote another key meanwhile: look again (the version check in ``build`` still guards the record)
                attempt += 1
                if attempt > 5:
                    raise

    async def put(self, record: DataExplorerSourceRecord, expected_version: Optional[int] = None) -> None:
        def build(values: dict[str, Any]) -> dict[str, Optional[str]]:
            check_source_version(record.name, self._parse(values.get(f"{ITEM_PREFIX}{record.name}")), expected_version)
            return {f"{ITEM_PREFIX}{record.name}": json.dumps(record.to_json(), ensure_ascii=False, separators=(",", ":"))}

        await self._change(build)

    async def delete(self, name: str) -> bool:
        return await self._change(lambda values: {f"{ITEM_PREFIX}{name}": None} if f"{ITEM_PREFIX}{name}" in values else None)
