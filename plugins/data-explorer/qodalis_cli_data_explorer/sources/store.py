"""What the two stores of source records share."""

from __future__ import annotations

from typing import Optional

from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceError, DataExplorerSourceRecord, DataExplorerSourceStore

__all__ = ["DataExplorerSourceStore", "check_source_version", "stored_source_of"]


def check_source_version(name: str, current: Optional[DataExplorerSourceRecord], expected_version: Optional[int]) -> None:
    """Refuses a write whose expected version is not the stored one (0: the record must not exist)."""
    if expected_version is not None and (current.version if current is not None else 0) != expected_version:
        raise DataExplorerSourceError("version_conflict", f"the source {name} was changed meanwhile")


def stored_source_of(value: object) -> Optional[DataExplorerSourceRecord]:
    """A record read back from a file or the settings store, or ``None`` when it is not one (a damaged entry is dropped)."""
    return DataExplorerSourceRecord.from_json(value)
