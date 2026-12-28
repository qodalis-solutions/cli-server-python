"""Helpers of the stored data explorer source tests: a fake source type whose providers record what happens to them, and servers over a temporary data folder.

Ported from the helpers inside cli-server-node ``src/__tests__/data-explorer-sources*.test.ts``."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import (
    DataExplorerLanguage,
    DataExplorerOutputFormat,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerSchemaResult,
    IDataExplorerProvider,
)
from qodalis_cli_server_abstractions.connections import CliConnectionInput
from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceType

DE = "/api/qcli/data-explorer"
PASSWORD = "p@ss:w/rd?#%-secret"


@dataclass
class Calls:
    created: list[str] = field(default_factory=list)
    disposed: list[str] = field(default_factory=list)
    started: int = 0


class FakeProvider(IDataExplorerProvider):
    """Answers ``select 1``; a query with ``hang`` waits for its signal."""

    def __init__(self, calls: Calls, name: str) -> None:
        self.calls = calls
        self.name = name

    async def execute_async(self, context: Any) -> DataExplorerResult:
        self.calls.started += 1
        if "hang" in context.query and context.signal is not None:
            await context.signal.wait()
            raise RuntimeError("aborted")
        return DataExplorerResult(
            success=True, source=context.options.name, language=DataExplorerLanguage.SQL, default_output_format=DataExplorerOutputFormat.TABLE,
            execution_time=0, columns=["n"], rows=[[1]], row_count=1, truncated=False, error=None,
        )

    async def get_schema_async(self, options: Any) -> Optional[DataExplorerSchemaResult]:
        return DataExplorerSchemaResult(source=self.name, tables=[])

    async def dispose_async(self) -> None:
        self.calls.disposed.append(self.name)


def fake_type(calls: Calls, **over: Any) -> DataExplorerSourceType:
    def create(connection: Any, source: Any) -> IDataExplorerProvider:
        calls.created.append(f"{source.name}@{connection.settings.get('file')}")
        return FakeProvider(calls, source.name)

    values: dict[str, Any] = dict(
        type="fake", title="Fake", connection_types=["sqlite"], language=DataExplorerLanguage.SQL,
        default_output_format=DataExplorerOutputFormat.TABLE, create=create,
    )
    values.update(over)
    return DataExplorerSourceType(**values)


class Rig:
    def __init__(self, cli: Any, calls: Calls, folder: str) -> None:
        self.cli = cli
        self.calls = calls
        self.dir = folder
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=cli.app), base_url="http://testserver")

    @property
    def manager(self) -> Any:
        return self.cli.builder.plugin_services.get("data-explorer.sources")

    @property
    def connections(self) -> Any:
        return self.cli.builder.connections

    async def db(self, name: str, file: Optional[str] = None) -> Any:
        return await self.connections.create(CliConnectionInput(name=name, type="sqlite", settings={"file": os.path.join(self.dir, file or f"{name}.db")}))

    async def run(self, source: str, query: str = "select 1") -> Any:
        return await self.client.post(f"{DE}/execute", json={"source": source, "query": query})

    async def stop(self) -> None:
        await self.client.aclose()
        stop_server(self.cli)


def stop_server(cli: Any) -> None:
    manager = cli.builder.plugin_services.get("data-explorer.sources")
    if manager is not None:
        manager.stop()
    if cli.builder.connections is not None:
        cli.builder.connections.stop()
    if cli.builder.secrets is not None:
        cli.builder.secrets.stop()


async def boot(folder: str, calls: Optional[Calls] = None, configure: Optional[Callable[[Any], None]] = None, **options: Any) -> Rig:
    calls = calls or Calls()
    cli = create_cli_server(CliServerOptions(data_dir=folder, allow_anonymous_admin=True, configure=configure, **options))
    await cli.server_plugins.ready()
    return Rig(cli, calls, folder)


async def rig(
    types: Optional[Callable[[Calls], list[DataExplorerSourceType]]] = None, code_source: bool = False, stored: Optional[list[dict[str, Any]]] = None,
) -> Rig:
    import json

    folder = new_folder("sources-")
    calls = Calls()
    if stored:
        os.makedirs(os.path.join(folder, "data-explorer"))
        with open(os.path.join(folder, "data-explorer", "sources.json"), "w", encoding="utf-8") as f:
            json.dump({"items": stored}, f)

    def configure(b: Any) -> None:
        for t in (types or (lambda c: [fake_type(c)]))(calls):
            b.add_data_explorer_source_type(t)
        if code_source:
            b.add_data_explorer_provider(FakeProvider(calls, "codesrc"), DataExplorerProviderOptions(name="codesrc", description="In code", language=DataExplorerLanguage.SQL))

    return await boot(folder, calls, configure)


_ROOT: list[str] = []


def new_folder(prefix: str) -> str:
    """A folder for one test under one root per process that is removed when the process ends: a server writes files (the notifications) a little after a
    test stopped it, so removing the folder right at the end of the test can leave a new one behind."""
    if not _ROOT:
        import atexit

        _ROOT.append(tempfile.mkdtemp(prefix="qcli-de-"))
        atexit.register(shutil.rmtree, _ROOT[0], ignore_errors=True)
    return tempfile.mkdtemp(prefix=prefix, dir=_ROOT[0])


def cleanup(*rigs: Rig) -> None:
    for r in rigs:
        shutil.rmtree(r.dir, ignore_errors=True)


def make_sqlite(folder: str, name: str = "app.db") -> str:
    file = os.path.join(folder, name)
    db = sqlite3.connect(file)
    db.executescript("create table t(a integer, b text); insert into t values (1,'x'),(2,'y');")
    db.commit()
    db.close()
    return file
