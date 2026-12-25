"""A data source's schema is kept in the server's cache for 600 seconds; refresh=1 reads it again at most once every 10 seconds; hiding a table changes the key."""

from __future__ import annotations

import pytest

from qodalis_cli.cache import CliCache
from qodalis_cli_data_explorer import DataExplorerRegistry
from qodalis_cli_data_explorer.data_explorer_registry import DataExplorerRegistryEntry
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_server_abstractions.cache import MemoryCacheStore
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerSchemaColumn, DataExplorerSchemaResult, DataExplorerSchemaTable

pytestmark = pytest.mark.asyncio


class Provider:
    def __init__(self) -> None:
        self.calls = 0

    async def get_schema_async(self, options):
        self.calls += 1
        return DataExplorerSchemaResult(source="main", tables=[DataExplorerSchemaTable(name="a", type="table", columns=[DataExplorerSchemaColumn(name="id", type="int")]), DataExplorerSchemaTable(name="b", type="table")])


def registry(cached: bool = True) -> DataExplorerRegistry:
    r = DataExplorerRegistry()
    if cached:
        r.schema_cache = CliCache(MemoryCacheStore()).namespace("data-explorer")
    return r


async def test_one_introspection_for_many_readers_a_refresh_asks_the_source_again_at_most_every_10_seconds_and_without_a_cache_each_call_asks():
    p, r = Provider(), registry()
    options = DataExplorerProviderOptions(name="main", description="d")
    entry = DataExplorerRegistryEntry(p, options)
    first = await r.schema_of(entry)
    assert [t.name for t in first.tables] == ["a", "b"] and await r.schema_of(entry) == first and p.calls == 1
    assert first.tables[0].columns[0].name == "id"
    await r.schema_of(entry, refresh=True)
    assert p.calls == 2
    await r.schema_of(entry, refresh=True)
    assert p.calls == 2  # served from the cache: refreshed a moment ago
    plain = registry(cached=False)
    await plain.schema_of(entry)
    await plain.schema_of(entry)
    assert p.calls == 4


async def test_hiding_a_table_changes_the_key_so_an_old_schema_is_never_served():
    p, r = Provider(), registry()
    options = DataExplorerProviderOptions(name="main", description="d")
    assert [t.name for t in (await r.schema_of(DataExplorerRegistryEntry(p, options))).tables] == ["a", "b"]
    hidden = DataExplorerProviderOptions(name="main", description="d", allowed_objects=["a"])
    assert [t.name for t in (await r.schema_of(DataExplorerRegistryEntry(p, hidden))).tables] == ["a"] and p.calls == 2
