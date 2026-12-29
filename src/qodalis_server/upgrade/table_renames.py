"""The table rename of the first start, for a host: ``rename_tables(connection, names)``.  The migration runner does it for every store on its own
(``QdMigrationRunner``: the tables of its sources and its history, then ``qcli-<x>`` -> ``qd-<x>`` in the history); a host that opens a database
itself calls this once before it reads any store.  Needs the databases plugin."""

from __future__ import annotations

from typing import Any, Optional, Sequence

__all__ = ["rename_tables"]


async def rename_tables(connection: Any, names: Sequence[str], schema: Optional[str] = None, owns_schema: bool = False) -> list[str]:
    """Renames the ``Qcli<Base>`` of every ``Qd<Base>`` in ``names`` that exists under the old name only, with its keys and indexes (one transaction where the
    database allows it); returns the new names it renamed.  Both names present raises ``QdTableRenameConflict`` naming both.  ``owns_schema``: the
    host renames in its own migration, nothing happens here."""
    from qodalis_server_databases import rename_old_prefix_tables

    async with connection.session() as db:
        return await rename_old_prefix_tables(db, names, schema, owns_schema)
