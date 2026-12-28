"""Where the connection records are kept: a JSON file, or the server's settings store (shared by the copies of a server)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_cli_server_abstractions import CliConfigConflictError, ICliConfigStore
from qodalis_cli_server_abstractions.connections import (
    CliConnectionDocument,
    CliConnectionError,
    CliStoredConnection,
    ICliConnectionStore,
)


def _check_version(name: str, current: Optional[CliStoredConnection], expected_version: Optional[int]) -> None:
    if expected_version is not None and (current.version if current is not None else 0) != expected_version:
        raise CliConnectionError("version_conflict", f"the connection {name} was changed meanwhile")


def _defaults_of(value: Any) -> dict[str, str]:
    return {k: n for k, n in value.items() if isinstance(n, str)} if isinstance(value, dict) else {}


def _ids_of(value: Any) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _copy(record: CliStoredConnection) -> CliStoredConnection:
    return CliStoredConnection.from_json(json.loads(json.dumps(record.to_json()))) or record


class JsonFileConnectionStore(ICliConnectionStore):
    """Records in a JSON file ``{"format": 1, "items": [...], "defaults": {<kind>: <name>}, "upgraded": [...]}``: read once, rewritten on every change
    (temporary file, then rename, mode 0600).  A file that does not parse is moved to ``<file>.corrupt-<time>`` and the store starts empty."""

    shared = False

    def __init__(self, file: str, logger: Any = None) -> None:
        self.file = file
        self._logger = logger
        self._doc: Optional[tuple[dict[str, CliStoredConnection], dict[str, str], list[str]]] = None

    def _read(self) -> tuple[dict[str, CliStoredConnection], dict[str, str], list[str]]:
        if self._doc is not None:
            return self._doc
        items: dict[str, CliStoredConnection] = {}
        defaults: dict[str, str] = {}
        upgraded: list[str] = []
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                text = f.read()
            try:
                parsed = json.loads(text) if text.strip() else {}
                if not isinstance(parsed, dict) or ("items" in parsed and not isinstance(parsed["items"], list)):
                    raise ValueError("not a connections file")
                for raw in parsed.get("items") or []:
                    record = CliStoredConnection.from_json(raw)
                    if record is not None:
                        items[record.name] = record
                defaults = _defaults_of(parsed.get("defaults"))
                upgraded = _ids_of(parsed.get("upgraded"))
            except ValueError as err:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z").replace(":", "-").replace(".", "-")
                aside = f"{self.file}.corrupt-{stamp}"
                os.replace(self.file, aside)
                items, defaults, upgraded = {}, {}, []
                if self._logger is not None:
                    self._logger.warning(f"connections file {self.file} is corrupt ({err}); moved to {os.path.basename(aside)}, starting empty")
        self._doc = (items, defaults, upgraded)
        return self._doc

    def _save(self, items: dict[str, CliStoredConnection], defaults: dict[str, str], upgraded: list[str]) -> None:
        directory = os.path.dirname(os.path.abspath(self.file))
        os.makedirs(directory, exist_ok=True)
        temp = f"{self.file}.{os.getpid()}.tmp"
        body = {"format": 1, "items": [r.to_json() for r in items.values()], "defaults": defaults, "upgraded": upgraded}
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(body, indent=2, ensure_ascii=False) + "\n")
        os.chmod(temp, 0o600)
        os.replace(temp, self.file)
        self._doc = (items, defaults, upgraded)

    async def load(self) -> CliConnectionDocument:
        items, defaults, upgraded = self._read()
        return CliConnectionDocument(items=[_copy(r) for r in items.values()], defaults=dict(defaults), upgraded=list(upgraded))

    async def put_item(self, record: CliStoredConnection, expected_version: Optional[int] = None) -> None:
        items, defaults, upgraded = self._read()
        _check_version(record.name, items.get(record.name), expected_version)
        nxt = dict(items)
        nxt[record.name] = _copy(record)
        self._save(nxt, defaults, upgraded)

    async def delete_item(self, name: str) -> bool:
        items, defaults, upgraded = self._read()
        if name not in items:
            return False
        nxt = dict(items)
        del nxt[name]
        self._save(nxt, defaults, upgraded)
        return True

    async def put_defaults(self, defaults: dict[str, str]) -> None:
        items, _, upgraded = self._read()
        self._save(items, dict(defaults), upgraded)

    async def put_upgraded(self, upgraded: list[str]) -> None:
        items, defaults, _ = self._read()
        self._save(items, defaults, list(upgraded))


_PROVIDER = "qcli.connections"
_SECTION = "items"
_ITEM_PREFIX = "item."


def _json(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


class ConfigStoreConnectionStore(ICliConnectionStore):
    """Records in the server's settings store (provider ``qcli.connections``, section ``items``): one key ``item.<name>`` per record holding its JSON, and
    the keys ``defaults`` and ``upgraded``.  Copies of a server sharing the store share the records."""

    shared = True

    def __init__(self, store: ICliConfigStore) -> None:
        self._store = store

    @staticmethod
    def _parse(value: Any) -> Optional[CliStoredConnection]:
        return CliStoredConnection.from_json(_json(value))

    async def load(self) -> CliConnectionDocument:
        section = await self._store.read(_PROVIDER, _SECTION)
        items = [r for key, value in section.values.items() if key.startswith(_ITEM_PREFIX) and (r := self._parse(value)) is not None]
        return CliConnectionDocument(items=items, defaults=_defaults_of(_json(section.values.get("defaults"))), upgraded=_ids_of(_json(section.values.get("upgraded"))))

    async def _change(self, build: Any) -> bool:
        attempt = 0
        while True:
            section = await self._store.read(_PROVIDER, _SECTION)
            changes = build(section.values)
            if changes is None:
                return False
            try:
                await self._store.write(_PROVIDER, _SECTION, changes, section.version)
                return True
            except CliConfigConflictError:
                # Another copy wrote another key meanwhile: look again (the version check in ``build`` still guards the record)
                attempt += 1
                if attempt > 5:
                    raise

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    async def put_item(self, record: CliStoredConnection, expected_version: Optional[int] = None) -> None:
        def build(values: dict[str, Any]) -> dict[str, Optional[str]]:
            _check_version(record.name, self._parse(values.get(f"{_ITEM_PREFIX}{record.name}")), expected_version)
            return {f"{_ITEM_PREFIX}{record.name}": self._dump(record.to_json())}

        await self._change(build)

    async def delete_item(self, name: str) -> bool:
        return await self._change(lambda values: {f"{_ITEM_PREFIX}{name}": None} if f"{_ITEM_PREFIX}{name}" in values else None)

    async def put_defaults(self, defaults: dict[str, str]) -> None:
        await self._change(lambda values: {"defaults": self._dump(defaults)})

    async def put_upgraded(self, upgraded: list[str]) -> None:
        await self._change(lambda values: {"upgraded": self._dump(upgraded)})
