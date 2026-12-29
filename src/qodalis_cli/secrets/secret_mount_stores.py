"""Where the mounts are kept: a JSON file in the data folder, or the server's settings store (shared by the copies of a server)."""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_cli_server_abstractions import CliConfigConflictError, CliSecretMountError, ICliConfigStore, ICliSecretMountStore


def _check_version(id: str, current: Optional[dict[str, Any]], expected: Optional[int]) -> None:  # noqa: A002
    if expected is not None and (current.get("version", 0) if current is not None else 0) != expected:
        raise CliSecretMountError("version_conflict", f"the mount {id} was changed meanwhile")


def _meta_of(value: Any) -> dict[str, dict[str, Any]]:
    return {k: m for k, m in value.items() if isinstance(m, dict)} if isinstance(value, dict) else {}


def _record(value: Any) -> Optional[dict[str, Any]]:
    return value if isinstance(value, dict) and isinstance(value.get("id"), str) else None


class JsonFileSecretMountStore(ICliSecretMountStore):
    """Mounts in a JSON file ``{"format": 1, "items": [...], "meta": {<vault name>: {...}}}`` in the data folder: read once, rewritten on every change
    (temporary file, then rename, mode 0600).  It holds the mounts' plain settings and the local dates and descriptions of mounted secrets, never a value
    that came from a backend.  A file that does not parse is moved to ``<file>.corrupt-<time>`` and the store starts empty."""

    shared = False

    def __init__(self, file: str, logger: Any = None) -> None:
        self.file = file
        self._logger = logger
        self._doc: Optional[tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = None

    def _read(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        if self._doc is not None:
            return self._doc
        items: dict[str, dict[str, Any]] = {}
        meta: dict[str, dict[str, Any]] = {}
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                text = f.read()
            try:
                parsed = json.loads(text) if text.strip() else {}
                if not isinstance(parsed, dict) or ("items" in parsed and not isinstance(parsed["items"], list)):
                    raise ValueError("not a mounts file")
                for raw in parsed.get("items") or []:
                    record = _record(raw)
                    if record is not None:
                        items[record["id"]] = record
                meta = _meta_of(parsed.get("meta"))
            except ValueError as err:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z").replace(":", "-").replace(".", "-")
                aside = f"{self.file}.corrupt-{stamp}"
                os.replace(self.file, aside)
                items, meta = {}, {}
                if self._logger is not None:
                    self._logger.warning(f"mounts file {self.file} is corrupt ({err}); moved to {os.path.basename(aside)}, starting empty")
        self._doc = (items, meta)
        return self._doc

    def _save(self, items: dict[str, dict[str, Any]], meta: dict[str, dict[str, Any]]) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.file)), exist_ok=True)
        temp = f"{self.file}.{os.getpid()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps({"format": 1, "items": list(items.values()), "meta": meta}, indent=2, ensure_ascii=False) + "\n")
        os.chmod(temp, 0o600)
        os.replace(temp, self.file)
        self._doc = (items, meta)

    async def load(self) -> dict[str, Any]:
        items, meta = self._read()
        return {"items": [copy.deepcopy(r) for r in items.values()], "meta": copy.deepcopy(meta)}

    async def put_item(self, record: dict[str, Any], expected_version: Optional[int] = None) -> None:
        items, meta = self._read()
        _check_version(record["id"], items.get(record["id"]), expected_version)
        nxt = dict(items)
        nxt[record["id"]] = copy.deepcopy(record)
        self._save(nxt, meta)

    async def delete_item(self, id: str) -> bool:  # noqa: A002
        items, meta = self._read()
        if id not in items:
            return False
        nxt = dict(items)
        del nxt[id]
        self._save(nxt, meta)
        return True

    async def put_meta(self, name: str, meta: Optional[dict[str, Any]]) -> None:
        items, current = self._read()
        nxt = dict(current)
        if meta:
            nxt[name] = copy.deepcopy(meta)
        else:
            nxt.pop(name, None)
        self._save(items, nxt)


_PROVIDER = "qcli.secrets"
_SECTION = "mounts"
_ITEM_PREFIX = "item."


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


class ConfigStoreSecretMountStore(ICliSecretMountStore):
    """Mounts in the server's settings store (provider ``qcli.secrets``, section ``mounts``): a key ``item.<id>`` per mount and the key ``meta`` (JSON).
    Copies sharing the store share the mounts."""

    shared = True

    def __init__(self, store: ICliConfigStore) -> None:
        self._store = store

    async def load(self) -> dict[str, Any]:
        section = await self._store.read(_PROVIDER, _SECTION)
        items = [r for key, value in section.values.items() if key.startswith(_ITEM_PREFIX) and (r := _record(_parse(value))) is not None]
        return {"items": items, "meta": _meta_of(_parse(section.values.get("meta")))}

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
                attempt += 1
                if attempt > 5:
                    raise

    async def put_item(self, record: dict[str, Any], expected_version: Optional[int] = None) -> None:
        def build(values: dict[str, Any]) -> dict[str, Optional[str]]:
            _check_version(record["id"], _record(_parse(values.get(f"{_ITEM_PREFIX}{record['id']}"))), expected_version)
            return {f"{_ITEM_PREFIX}{record['id']}": _dump(record)}

        await self._change(build)

    async def delete_item(self, id: str) -> bool:  # noqa: A002
        return await self._change(lambda values: {f"{_ITEM_PREFIX}{id}": None} if f"{_ITEM_PREFIX}{id}" in values else None)

    async def put_meta(self, name: str, meta: Optional[dict[str, Any]]) -> None:
        def build(values: dict[str, Any]) -> dict[str, Optional[str]]:
            all_meta = _meta_of(_parse(values.get("meta")))
            if meta:
                all_meta[name] = meta
            else:
                all_meta.pop(name, None)
            return {"meta": _dump(all_meta)}

        await self._change(build)


class MemorySecretMountStore(ICliSecretMountStore):
    """Mounts in memory only (tests, and a host that keeps none)."""

    shared = False

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._meta: dict[str, dict[str, Any]] = {}

    async def load(self) -> dict[str, Any]:
        return {"items": [copy.deepcopy(r) for r in self._items.values()], "meta": copy.deepcopy(self._meta)}

    async def put_item(self, record: dict[str, Any], expected_version: Optional[int] = None) -> None:
        _check_version(record["id"], self._items.get(record["id"]), expected_version)
        self._items[record["id"]] = copy.deepcopy(record)

    async def delete_item(self, id: str) -> bool:  # noqa: A002
        return self._items.pop(id, None) is not None

    async def put_meta(self, name: str, meta: Optional[dict[str, Any]]) -> None:
        if meta:
            self._meta[name] = copy.deepcopy(meta)
        else:
            self._meta.pop(name, None)
