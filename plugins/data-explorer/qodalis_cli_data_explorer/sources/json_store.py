"""Source records in a JSON file ``{"format": 1, "items": [...]}``: read once, rewritten on every change (temporary file, then rename, mode 0600).  A file that
does not parse is moved to ``<file>.corrupt-<time>`` and the store starts empty.  One server process owns the file."""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceRecord, DataExplorerSourceStore

from .store import check_source_version, stored_source_of


class JsonFileDataExplorerSourceStore(DataExplorerSourceStore):
    shared = False

    def __init__(self, file: str, logger: Any = None) -> None:
        self.file = file
        self._logger = logger
        self._items: Optional[dict[str, DataExplorerSourceRecord]] = None

    def _read(self) -> dict[str, DataExplorerSourceRecord]:
        if self._items is not None:
            return self._items
        items: dict[str, DataExplorerSourceRecord] = {}
        if os.path.exists(self.file):
            with open(self.file, encoding="utf-8") as f:
                text = f.read()
            try:
                parsed = json.loads(text) if text.strip() else {}
                if not isinstance(parsed, dict) or ("items" in parsed and not isinstance(parsed["items"], list)):
                    raise ValueError("not a sources file")
                for raw in parsed.get("items") or []:
                    record = stored_source_of(raw)
                    if record is not None:
                        items[record.name] = record
            except ValueError as err:
                stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z").replace(":", "-").replace(".", "-")
                aside = f"{self.file}.corrupt-{stamp}"
                os.replace(self.file, aside)
                items = {}
                if self._logger is not None:
                    self._logger.warning(f"data explorer sources file {self.file} is corrupt ({err}); moved to {os.path.basename(aside)}, starting empty")
        self._items = items
        return items

    def _save(self, items: dict[str, DataExplorerSourceRecord]) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.file)), exist_ok=True)
        temp = f"{self.file}.{os.getpid()}.tmp"
        body = {"format": 1, "items": [r.to_json() for r in items.values()]}
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(body, indent=2, ensure_ascii=False) + "\n")
        os.chmod(temp, 0o600)
        os.replace(temp, self.file)
        self._items = items

    async def list(self) -> list[DataExplorerSourceRecord]:
        return [copy.deepcopy(r) for r in self._read().values()]

    async def get(self, name: str) -> Optional[DataExplorerSourceRecord]:
        record = self._read().get(name)
        return copy.deepcopy(record) if record is not None else None

    async def put(self, record: DataExplorerSourceRecord, expected_version: Optional[int] = None) -> None:
        items = self._read()
        check_source_version(record.name, items.get(record.name), expected_version)
        following = dict(items)
        following[record.name] = copy.deepcopy(record)
        self._save(following)

    async def delete(self, name: str) -> bool:
        items = self._read()
        if name not in items:
            return False
        following = dict(items)
        del following[name]
        self._save(following)
        return True
