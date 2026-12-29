"""Report definition sources (contract 2026-12-20): the source interface, every built-in source with ``code`` and ``seed``, reloads,
conflicts, errors, the API fields and routes, the terminal and MCP commands, the settings, the url source's address checks and the
shared vectors."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server_reports import (
    QdReportsBuilder,
    ReportError,
    ConfigurationSource,
    FilesSource,
    LoadedDefinition,
    MemoryReportsStore,
    ReportSourceError,
    UrlSource,
)
from qodalis_server_reports.builder import ReportsAttentionProvider
from qodalis_server_reports.commands_author import fetch_url
from qodalis_server_reports.definition_sources import SOURCE_ERROR_EVENT, SourceContentError, definitions_of_text
from qodalis_server_reports.mcp_tools import ReportsMcpToolProvider
from qodalis_server_reports.records import ReportsCaller
from qodalis_server_reports.sql_store import SqlReportsStore

from .reports_helpers import ADMIN, EVERYTHING, build_plugin, client_of, user
from .test_reports_commands import Terminal

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "reports" / "2026-12-20-report-definition-sources-vectors.json").read_text("utf-8"))


def definition(id_: str = "a", **over: Any) -> dict:
    return {"id": id_, "title": f"Report {id_}", "parameters": [], "datasets": [{"id": "d", "source": {"provider": "code", "source": "x"}}],
            "blocks": [{"id": "t", "type": "table", "dataset": "d"}], **over}


def write(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), "utf-8")
    return path


ADMIN_CALLER = ReportsCaller()


class Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def publish(self, name: str, payload: Any = None) -> None:
        self.events.append((name, payload))

    def subscribe(self, name: str, fn: Any) -> Any:
        return lambda: None


def harness(tmp_path: Path, *sources: Any, store: Any = None, settings: Any = None, bus: Bus | None = None, **kw: Any):
    def configure(b: QdReportsBuilder, _explorer: Any) -> None:
        b.state_dir(str(tmp_path / "state"))
        b.add_data_source("x", lambda params, ctx: [{"a": 1}])
        for s in sources:
            b.add_definition_source(s, **kw)
        if store is not None:
            b.use_store(store)
        if settings is not None:
            b.use_definition_settings(settings)
        if bus is not None:
            b.set_event_bus(bus)

    return build_plugin(str(tmp_path), configure=configure)


async def rows_of(service: Any) -> list[dict]:
    """The definition sources of the API without the built-in ``code`` and ``plugins`` rows."""
    return [r for r in await service.list_definition_sources(ADMIN_CALLER) if r["id"] not in ("code", "plugins")]


async def failing_reload(service: Any, id_: str) -> str:
    """Reloads a source that fails: 422 ``source_error`` with the message (the previous reports stay)."""
    with pytest.raises(ReportError) as e:
        await service.reload_definition_source(id_, ADMIN_CALLER)
    assert e.value.code == "source_error" and e.value.status == 422 and e.value.extra == {"source": id_}
    return e.value.message


async def list_ids(service: Any) -> list[str]:
    return [r["id"] for r in (await service.list_reports({}, ADMIN_CALLER))["items"]]


# ---------------------------------------------------------------------------------------------- vectors


@pytest.mark.parametrize("case", VECTORS["contents"], ids=lambda c: c["name"])
def test_content_vectors(case: dict) -> None:
    expected = case["expected"]
    if "ids" in expected:
        assert [d["id"] for d in definitions_of_text(case["content"])] == expected["ids"]
        return
    with pytest.raises(SourceContentError) as e:
        definitions_of_text(case["content"])
    assert {"path": e.value.path, "message": e.value.message} == expected["error"]


# ---------------------------------------------------------------------------------------------- configuration


async def test_configuration_code_mode(tmp_path: Path) -> None:
    h = harness(tmp_path, ConfigurationSource({"sales": definition("sales"), "ops": json.dumps(definition("ops"))}))
    s = h.service
    await s.start()
    assert sorted(await list_ids(s)) == ["ops", "sales"]
    got = await s.get_report("sales", ADMIN_CALLER)
    assert got["origin"] == "code" and got["originSource"] == "configuration" and got["originDetail"] == "configuration:sales"
    assert got["originTitle"] == "Configuration"
    assert (await s.list_reports({}, ADMIN_CALLER))["items"][0]["originTitle"] == "Configuration"
    listed = (await s.list_reports({"origin": "configuration"}, ADMIN_CALLER))["items"]
    assert {i["id"] for i in listed} == {"ops", "sales"} and all(i["originSource"] == "configuration" for i in listed)
    assert (await s.list_reports({"origin": "files"}, ADMIN_CALLER))["total"] == 0
    # read-only like a code report; Duplicate makes an editable UI copy
    with pytest.raises(ReportError) as e:
        await s.update_report("sales", definition("sales", version=1), ADMIN_CALLER)
    assert e.value.code == "code_report" and e.value.status == 409
    with pytest.raises(ReportError):
        await s.delete_report("sales", ADMIN_CALLER)
    copy = await s.duplicate_report("sales", {"id": "sales-copy"}, ADMIN_CALLER)
    assert copy["origin"] == "ui"
    assert "originSource" not in (await s.get_report("sales-copy", ADMIN_CALLER))
    # the export is the definition itself, without origin fields
    assert "originSource" not in await s.definition_json("sales", ADMIN_CALLER)


async def test_configuration_forms(tmp_path: Path) -> None:
    for data, ids in [(definition("one"), ["one"]), ([definition("p"), definition("q")], ["p", "q"]), ({"definitions": [definition("w")]}, ["w"])]:
        h = harness(tmp_path / ids[0], ConfigurationSource(data))
        await h.service.start()
        assert sorted(await list_ids(h.service)) == ids


# ---------------------------------------------------------------------------------------------- files, directory


async def test_files_source_reload_add_change_remove(tmp_path: Path) -> None:
    write(tmp_path / "defs" / "a.json", definition("a"))
    write(tmp_path / "defs" / "b.json", [definition("b1"), definition("b2")])
    write(tmp_path / "defs" / "notes.txt", "ignored")
    h = harness(tmp_path, FilesSource(["defs/*.json", "defs/**/*.json"], base_dir=str(tmp_path)))
    s = h.service
    await s.start()
    assert sorted(await list_ids(s)) == ["a", "b1", "b2"]
    got = await s.get_report("b1", ADMIN_CALLER)
    assert got["originSource"] == "files" and got["originDetail"] == "defs/b.json"
    write(tmp_path / "defs" / "c.json", definition("c"))
    write(tmp_path / "defs" / "a.json", definition("a", title="Changed"))
    (tmp_path / "defs" / "b.json").unlink()
    row = await s.reload_definition_source("files", ADMIN_CALLER)
    assert row["reports"] == 2 and "error" not in row
    assert sorted(await list_ids(s)) == ["a", "c"]
    assert (await s.get_report("a", ADMIN_CALLER))["title"] == "Changed"


async def test_files_source_watches_and_debounces(tmp_path: Path) -> None:
    write(tmp_path / "a.json", definition("a"))
    src = FilesSource(["*.json"], base_dir=str(tmp_path), poll_seconds=0.05, debounce_seconds=0.05)
    h = harness(tmp_path, src)
    await h.service.start()
    assert await list_ids(h.service) == ["a"]
    write(tmp_path / "b.json", definition("b"))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if len(await list_ids(h.service)) == 2:
            break
    assert sorted(await list_ids(h.service)) == ["a", "b"]
    h.service.dispose()


async def test_directory_source_recursive_and_missing(tmp_path: Path) -> None:
    write(tmp_path / "reports" / "a.json", definition("a"))
    write(tmp_path / "reports" / "deep" / "b.json", definition("b"))
    flat = QdReportsBuilder().background(False).state_dir(str(tmp_path / "s")).add_definition_directory("reports", base_dir=str(tmp_path)).build()
    await flat.service.start()
    assert await list_ids(flat.service) == ["a"]
    r = QdReportsBuilder().background(False).state_dir(str(tmp_path / "s")).add_definition_directory("reports", recursive=True, base_dir=str(tmp_path), id="rec").build()
    await r.service.start()
    assert sorted(await list_ids(r.service)) == ["a", "b"]
    missing = QdReportsBuilder().background(False).add_definition_directory("nope", base_dir=str(tmp_path)).build()
    with pytest.raises(ReportSourceError) as e:
        await missing.service.start()
    assert str(e.value) == "Reports: source directory: nope: directory not found"


async def test_missing_file_and_glob_without_matches(tmp_path: Path) -> None:
    ok = harness(tmp_path / "ok", FilesSource(["none/*.json"], base_dir=str(tmp_path)))
    await ok.service.start()
    assert await list_ids(ok.service) == []
    bad = harness(tmp_path / "bad", FilesSource(["missing.json"], base_dir=str(tmp_path)))
    with pytest.raises(ReportSourceError, match="source files: missing.json: file not found"):
        await bad.service.start()


# ---------------------------------------------------------------------------------------------- package


async def test_package_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "pkgs" / "defpkg"
    write(pkg / "__init__.py", "")
    write(pkg / "reports" / "one.json", definition("pkg-one"))
    write(pkg / "reports" / "two.json", [definition("pkg-two")])
    monkeypatch.syspath_prepend(str(tmp_path / "pkgs"))
    b = QdReportsBuilder().background(False).add_package_definitions("defpkg", "reports")
    plugin = b.build()
    await plugin.service.start()
    assert sorted(await list_ids(plugin.service)) == ["pkg-one", "pkg-two"]
    got = await plugin.service.get_report("pkg-one", ADMIN_CALLER)
    assert got["originSource"] == "embedded.defpkg" and got["originDetail"] == "reports/one.json"
    sys.modules.pop("defpkg", None)


# ---------------------------------------------------------------------------------------------- url


class Fetch:
    def __init__(self, body: Any) -> None:
        self.body = body
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, headers: dict) -> str:
        self.calls.append((url, headers))
        if isinstance(self.body, Exception):
            raise self.body
        return self.body if isinstance(self.body, str) else json.dumps(self.body)


async def test_url_source_refresh_cache_and_token(tmp_path: Path) -> None:
    fetch = Fetch(definition("remote"))
    src = UrlSource("https://example.com/r.json?secret=1", token="tok", cache_dir=str(tmp_path / "cache"), fetcher=fetch)
    assert src.id == "url.example.com"
    h = harness(tmp_path, src)
    await h.service.start()
    got = await h.service.get_report("remote", ADMIN_CALLER)
    assert got["originSource"] == "url.example.com" and got["originDetail"] == "https://example.com/r.json"
    assert fetch.calls[0][1]["Authorization"] == "Bearer tok"
    fetch.body = [definition("remote"), definition("remote2")]
    await h.service.reload_definition_source("url.example.com", ADMIN_CALLER)
    assert sorted(await list_ids(h.service)) == ["remote", "remote2"]
    # unreachable: the last good copy answers, also at the next start
    # unreachable on a reload: the previous set stays (the copy is for the start), the error is shown
    fetch.body = OSError("unreachable")
    assert "unreachable" in await failing_reload(h.service, "url.example.com")
    assert sorted(await list_ids(h.service)) == ["remote", "remote2"]
    again = harness(tmp_path / "again", UrlSource("https://example.com/r.json?secret=1", cache_dir=str(tmp_path / "cache"), fetcher=fetch))
    await again.service.start()
    assert sorted(await list_ids(again.service)) == ["remote", "remote2"]


async def test_url_source_unreachable_without_cache(tmp_path: Path) -> None:
    fetch = Fetch(OSError("unreachable"))
    h = harness(tmp_path, UrlSource("https://example.com/r.json", cache_dir=str(tmp_path / "c"), fetcher=fetch))
    await h.service.start()  # url sources do not fail the start by default
    rows = await rows_of(h.service)
    assert rows[0]["reports"] == 0 and "unreachable" in rows[0]["error"]
    strict = harness(tmp_path / "strict", UrlSource("https://example.com/r.json", cache_dir=str(tmp_path / "c2"), fetcher=fetch, fail_on_error=True))
    with pytest.raises(ReportSourceError, match=r"Reports: source url.example.com: https://example.com/r.json: unreachable"):
        await strict.service.start()


def test_url_source_address_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    import qodalis_server_reports.commands_author as ca

    def refused(url: str) -> str:
        with pytest.raises(Exception) as e:
            fetch_url(url, None, "url")
        return str(e.value)

    assert "https" in refused("http://example.com/x")
    assert "private" in refused("https://localhost/x")
    assert "private" in refused("https://127.0.0.1/x")
    assert "private" in refused("https://10.0.0.5/x")
    assert "private" in refused("https://[::1]/x")
    monkeypatch.setattr(ca, "_resolve", lambda host, port: ["93.184.216.34", "192.168.1.9"])  # one private address refuses it
    assert "private" in refused("https://sneaky.example.com/x")
    seen: list = []
    monkeypatch.setattr(ca, "_resolve", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(ca, "_http_get", lambda url, headers=None, label="", address=None: seen.append((url, headers, address)) or b"{}")
    assert fetch_url("https://good.example.com/x", {"Authorization": "Bearer t"}, "url") == "{}"
    assert seen == [("https://good.example.com/x", {"Authorization": "Bearer t"}, "93.184.216.34")]  # pinned to the checked address
    assert "private" in refused("https://100.64.0.1/x") and "private" in refused("https://[::ffff:10.0.0.1]/x") and "private" in refused("https://app.localhost/x")


# ---------------------------------------------------------------------------------------------- seed mode


async def test_seed_imports_once_and_never_touches_or_recreates(tmp_path: Path) -> None:
    write(tmp_path / "seed" / "a.json", definition("seeded"))
    h = harness(tmp_path, FilesSource(["seed/*.json"], base_dir=str(tmp_path), mode="seed"))
    s = h.service
    await h.service.start()
    got = await s.get_report("seeded", ADMIN_CALLER)
    assert got["origin"] == "ui" and got["version"] == 1 and got["originSource"] == "files"
    # editable
    saved = await s.update_report("seeded", {**definition("seeded", title="Mine"), "version": 1}, ADMIN_CALLER)
    assert saved["title"] == "Mine"
    # the source changes it: not applied
    write(tmp_path / "seed" / "a.json", definition("seeded", title="From the file"))
    await s.reload_definition_source("files", ADMIN_CALLER)
    assert (await s.get_report("seeded", ADMIN_CALLER))["title"] == "Mine"
    # deleted in the Console: not created again
    await s.delete_report("seeded", ADMIN_CALLER)
    await s.reload_definition_source("files", ADMIN_CALLER)
    assert await list_ids(s) == []
    # a new definition of the source is seeded
    write(tmp_path / "seed" / "b.json", definition("second"))
    await s.reload_definition_source("files", ADMIN_CALLER)
    assert await list_ids(s) == ["second"]


async def test_seed_remembers_deleted_ids_across_a_restart(tmp_path: Path) -> None:
    import sqlite3

    from qodalis_server_databases import sqlite_connection

    conn = sqlite_connection(sqlite3.connect(str(tmp_path / "r.db"), check_same_thread=False))
    store = SqlReportsStore(conn)
    source = lambda: ConfigurationSource({"s": definition("seeded")}, mode="seed")  # noqa: E731
    first = harness(tmp_path, source(), store=store)
    await first.service.start()
    await first.service.delete_report("seeded", ADMIN_CALLER)
    assert (tmp_path / "state" / "seeded.json").exists()
    assert json.loads((tmp_path / "state" / "seeded.json").read_text("utf-8")) == {"seeded:configuration": ["seeded"]}
    second = harness(tmp_path, source(), store=store)
    await second.service.start()
    assert await list_ids(second.service) == []


async def test_seed_skips_an_existing_ui_report_and_a_code_report(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = MemoryReportsStore()
    await store.save_definition({**definition("mine", title="UI version"), "origin": "ui", "version": 3})
    h = build_plugin(str(tmp_path), configure=lambda b, _e: (b.use_store(store), b.state_dir(str(tmp_path / "st")),
                                                           b.add_report(definition("coded")),
                                                           b.add_definition_source(ConfigurationSource({"x": [definition("mine"), definition("coded"), definition("fresh")]}, mode="seed"))))
    with caplog.at_level("WARNING"):
        await h.service.start()
    assert (await h.service.get_report("mine", ADMIN_CALLER))["title"] == "UI version"
    assert (await h.service.get_report("coded", ADMIN_CALLER))["origin"] == "code"
    assert (await h.service.get_report("fresh", ADMIN_CALLER))["origin"] == "ui"
    assert any('"coded"' in r.message and "skipped" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------------------------- conflicts and errors


async def test_conflicts_are_a_startup_error_naming_both_origins(tmp_path: Path) -> None:
    write(tmp_path / "a.json", definition("dup"))
    h = harness(tmp_path, ConfigurationSource({"k": definition("dup")}), FilesSource(["a.json"], base_dir=str(tmp_path)))
    with pytest.raises(ReportSourceError) as e:
        await h.service.start()
    message = str(e.value)
    assert message == 'Reports: source files: a.json: id: the id "dup" is also defined by source configuration (configuration:k)'
    with_code = build_plugin(str(tmp_path / "c"), configure=lambda b, _e: (b.add_report(definition("dup")), b.add_definition_source(ConfigurationSource({"k": definition("dup")}))))
    with pytest.raises(ReportSourceError, match=r'^Reports: source configuration: configuration:k: id: the id "dup" is also defined by code$'):
        await with_code.service.start()


async def test_conflict_on_reload_is_refused_and_the_previous_set_stays(tmp_path: Path) -> None:
    write(tmp_path / "a.json", definition("a"))
    bus = Bus()
    h = harness(tmp_path, ConfigurationSource({"k": definition("cfg")}), FilesSource(["*.json"], base_dir=str(tmp_path)), bus=bus)
    await h.service.start()
    write(tmp_path / "a.json", [definition("a", title="New"), definition("cfg")])
    assert "is also defined by source configuration (configuration:k)" in await failing_reload(h.service, "files")
    assert (await h.service.get_report("a", ADMIN_CALLER))["title"] == "Report a"
    assert (await h.service.get_report("cfg", ADMIN_CALLER))["originSource"] == "configuration"
    assert [e for e in bus.events if e[0] == SOURCE_ERROR_EVENT][0][1]["source"] == "files"


async def test_invalid_definition_at_startup_names_source_file_and_path(tmp_path: Path) -> None:
    write(tmp_path / "bad.json", definition("bad", blocks=[{"id": "t", "type": "table", "dataset": "missing"}]))
    h = harness(tmp_path, FilesSource(["bad.json"], base_dir=str(tmp_path)))
    with pytest.raises(ReportSourceError) as e:
        await h.service.start()
    assert str(e.value).startswith("Reports: source files: bad.json: blocks[0].dataset: ")
    write(tmp_path / "list.json", [definition("ok"), {"id": "x"}])
    h2 = harness(tmp_path / "2", FilesSource(["list.json"], base_dir=str(tmp_path)))
    with pytest.raises(ReportSourceError, match=r"^Reports: source files: list.json: \[1\]\.title: is required$"):
        await h2.service.start()
    write(tmp_path / "broken.json", "{not json")
    h3 = harness(tmp_path / "3", FilesSource(["broken.json"], base_dir=str(tmp_path)))
    with pytest.raises(ReportSourceError, match=r"^Reports: source files: broken.json: is not valid JSON$"):
        await h3.service.start()


async def test_fail_on_error_false_logs_and_goes_on(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    write(tmp_path / "bad.json", "[1]")
    h = harness(tmp_path, FilesSource(["bad.json"], base_dir=str(tmp_path)), ConfigurationSource({"k": definition("fine")}), fail_on_error=False)
    with caplog.at_level("WARNING"):
        await h.service.start()
    assert await list_ids(h.service) == ["fine"]
    assert "bad.json" in caplog.text
    rows = {r["id"]: r for r in await rows_of(h.service)}
    assert rows["files"]["error"].endswith("[0]: the definition must be an object") and rows["configuration"].get("error") is None


async def test_failed_reload_keeps_previous_raises_attention_and_clears(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    f = write(tmp_path / "a.json", definition("a"))
    bus = Bus()
    h = harness(tmp_path, FilesSource(["a.json"], base_dir=str(tmp_path)), bus=bus)
    await h.service.start()
    provider = ReportsAttentionProvider(h.service)
    assert await provider.get() == []
    f.write_text("oops")
    with caplog.at_level("WARNING"):
        message = await failing_reload(h.service, "files")
        await failing_reload(h.service, "files")  # the same error: logged and published once
    assert message == "Reports: source files: a.json: is not valid JSON"
    assert (await rows_of(h.service))[0]["error"] == message and (await rows_of(h.service))[0]["reports"] == 1
    assert await list_ids(h.service) == ["a"]
    items = await provider.get()
    assert len(items) == 1 and items[0].id == "reports.source:files" and items[0].level == "error" and items[0].source == "reports.source"
    assert items[0].title == 'Report source "Files" failed to load' and items[0].detail == message
    assert sum(1 for r in caplog.records if "is not valid JSON" in r.message) == 1
    assert [e[1] for e in bus.events if e[0] == SOURCE_ERROR_EVENT] == [{"source": "files", "message": message, "startup": False}]
    write(f, definition("a", title="Fixed"))
    row = await h.service.reload_definition_source("files", ADMIN_CALLER)
    assert "error" not in row and await provider.get() == []
    assert (await h.service.get_report("a", ADMIN_CALLER))["title"] == "Fixed"


async def test_a_host_made_source(tmp_path: Path) -> None:
    class Mine:
        id = "mine"
        title = "My store"
        mode = "code"
        calls = 0

        async def load(self, ctx: Any) -> list:
            Mine.calls += 1
            return [definition("m1"), LoadedDefinition(definition("m2"), "row 7")]

    h = harness(tmp_path, Mine())
    await h.service.start()
    rows = await rows_of(h.service)
    assert rows[0]["id"] == "mine" and rows[0]["title"] == "My store" and rows[0]["kind"] == "custom" and rows[0]["reports"] == 2
    assert (await h.service.get_report("m2", ADMIN_CALLER))["originDetail"] == "row 7"

    class Broken:
        id = "broken"

        async def load(self, ctx: Any) -> list:
            raise RuntimeError("store is down")

    bad = harness(tmp_path / "b", Broken())
    with pytest.raises(ReportSourceError, match="^Reports: source broken: store is down$"):
        await bad.service.start()
    with pytest.raises(ValueError):
        QdReportsBuilder().add_definition_source(SimpleNamespace(id="Bad Id", load=lambda c: [])).build()
    twice = QdReportsBuilder().add_definition_source(Mine()).add_definition_source(Mine())
    with pytest.raises(ValueError, match="already taken"):
        twice.build()


async def test_add_report_after_a_source_took_the_id_is_refused(tmp_path: Path) -> None:
    h = harness(tmp_path, ConfigurationSource({"k": definition("taken")}))
    await h.service.start()
    with pytest.raises(ValueError, match="definition source configuration"):
        h.service.add(definition("taken"))


# ---------------------------------------------------------------------------------------------- settings


async def test_settings_sources_are_rebuilt_live(tmp_path: Path) -> None:
    server_dir = tmp_path / "data"
    write(server_dir / "defs" / "a.json", definition("a"))
    write(server_dir / "one.json", definition("one"))
    spec = {"files": ["one.json"], "directory": "", "urls": [], "token": "", "mode": "code", "base_dir": str(server_dir)}
    h = harness(tmp_path, settings=lambda: dict(spec))
    s = h.service
    await s.start()
    assert await list_ids(s) == ["one"]
    assert (await s.get_report("one", ADMIN_CALLER))["originDetail"] == "one.json"
    spec.update(files=[], directory="defs", mode="seed")
    await s.definition_sources._sync_settings(False)
    assert await list_ids(s) == ["a"]
    assert (await s.get_report("a", ADMIN_CALLER))["origin"] == "ui"
    rows = {r["id"]: r for r in await rows_of(s)}
    assert list(rows) == ["settings.directory"] and rows["settings.directory"]["mode"] == "seed"
    spec.update(directory="", urls=["https://localhost/x.json"], mode="code")  # refused address: the error is shown, the start is not stopped
    await s.definition_sources._sync_settings(False)
    rows = await rows_of(s)
    assert [r["id"] for r in rows] == ["settings.url.localhost"] and "private" in rows[0]["error"]
    s.dispose()


# ---------------------------------------------------------------------------------------------- API


async def test_api_fields_routes_and_permissions(tmp_path: Path) -> None:
    write(tmp_path / "a.json", definition("a"))
    h = harness(tmp_path, FilesSource(["a.json"], base_dir=str(tmp_path)))
    await h.service.start()
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        listed = (await c.get(f"{ADMIN}?origin=files")).json()
        assert listed["total"] == 1 and listed["items"][0]["originSource"] == "files" and listed["items"][0]["originDetail"] == "a.json"
        one = (await c.get(f"{ADMIN}/a")).json()
        assert one["origin"] == "code" and one["originSource"] == "files"
        r = await c.put(f"{ADMIN}/a", json={**definition("a"), "version": 1})
        assert r.status_code == 409 and r.json()["code"] == "code_report"
        sources = (await c.get(f"{ADMIN}/definition-sources")).json()
        assert [(s["id"], s["kind"], s["mode"], s["reports"]) for s in sources] == [("code", "code", "code", 0), ("plugins", "plugins", "code", 0), ("files", "files", "code", 1)]
        assert sources[2]["title"] == "Files" and sources[2]["lastLoadedAt"] and "lastLoadedAt" not in sources[0]
        assert (await c.post(f"{ADMIN}/definition-sources/code/reload")).status_code == 409
        write(tmp_path / "b.json", definition("b"))
        h.plugin.service.definition_sources.states["files"].source.patterns.append("b.json")
        row = (await c.post(f"{ADMIN}/definition-sources/files/reload")).json()
        assert row["reports"] == 2
        write(tmp_path / "b.json", "nope")
        r = await c.post(f"{ADMIN}/definition-sources/files/reload")
        assert r.status_code == 422 and r.json()["code"] == "source_error" and r.json()["source"] == "files" and "b.json" in r.json()["error"]
        assert (await c.post(f"{ADMIN}/definition-sources/nope/reload")).status_code == 404
    async with client_of(h.plugin, headers=user("reports:read", "reports:run", "reports:write")) as c:
        assert (await c.get(f"{ADMIN}/definition-sources")).status_code == 403
        assert (await c.post(f"{ADMIN}/definition-sources/files/reload")).status_code == 403


# ---------------------------------------------------------------------------------------------- terminal and MCP


def test_terminal_origins(tmp_path: Path) -> None:
    b = (QdReportsBuilder().background(False).files_dir(str(tmp_path / "f")).link_secret("k").state_dir(str(tmp_path / "s"))
         .definitions_from_config({"k": definition("cfg")}))
    term = Terminal(b.build())
    code, text, _ = term.run("reports origins")
    assert code == 0 and "configuration" in text and "Configuration" in text and "plugins" in text
    code, text, _ = term.run("reports origins --json")
    assert [r["id"] for r in json.loads(text)] == ["code", "plugins", "configuration"]
    code, text, _ = term.run("reports origins reload configuration")
    assert code == 0 and "Reloaded configuration: 1 report." in text
    code, text, _ = term.run("reports origins reload nope")
    assert code == 1 and "nope" in text
    code, text, _ = term.run("reports list")
    assert "cfg" in text


async def test_mcp_reports_origins(tmp_path: Path) -> None:
    h = harness(tmp_path, ConfigurationSource({"k": definition("cfg")}))
    provider = ReportsMcpToolProvider(h.service)
    ctx = McpCallContext()
    tool = next(t for t in provider.get_tools(ctx) if t.name == "reports_origins")
    result = await tool.call({}, ctx)
    assert "configuration (configuration, code): 1 reports" in result.text
    assert result.structured["items"][2]["reports"] == 1
    denied = McpCallContext(auth=SimpleNamespace(user=SimpleNamespace(id="u", name="u"), user_id="u", user_name="u", can=lambda p: p == "reports:read"))
    assert (await tool.call({}, denied)).is_error


# ---------------------------------------------------------------------------------------------- seed mode of every built-in


@pytest.mark.parametrize("kind", ["directory", "package", "url", "configuration"])
async def test_every_built_in_source_in_seed_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    b = QdReportsBuilder().background(False).state_dir(str(tmp_path / "st")).add_data_source("x", lambda p, c: [])
    if kind == "directory":
        write(tmp_path / "d" / "one.json", definition("one"))
        b.add_definition_directory("d", base_dir=str(tmp_path), mode="seed")
    elif kind == "package":
        write(tmp_path / "pk" / "seedpkg" / "__init__.py", "")
        write(tmp_path / "pk" / "seedpkg" / "reports" / "one.json", definition("one"))
        monkeypatch.syspath_prepend(str(tmp_path / "pk"))
        b.add_package_definitions("seedpkg", mode="seed")
    elif kind == "url":
        b.add_definition_url("https://example.com/x.json", mode="seed", fetcher=Fetch(definition("one")))
    else:
        b.definitions_from_config({"k": definition("one")}, mode="seed")
    plugin = b.build()
    await plugin.service.start()
    got = await plugin.service.get_report("one", ADMIN_CALLER)
    assert got["origin"] == "ui" and got["originSource"] and (await rows_of(plugin.service))[0]["mode"] == "seed"
    sys.modules.pop("seedpkg", None)


async def test_code_reports_say_where_they_come_from_and_the_builtin_rows(tmp_path: Path) -> None:
    def configure(b: QdReportsBuilder, _e: Any) -> None:
        b.add_report(definition("by-code"))
        b.on_start(lambda service: service.add(definition("by-plugin")))

    h = build_plugin(str(tmp_path), configure=configure)
    await h.service.start()
    assert (await h.service.get_report("by-code", ADMIN_CALLER))["originSource"] == "code"
    assert (await h.service.get_report("by-plugin", ADMIN_CALLER))["originSource"] == "plugins"
    assert [r["id"] for r in (await h.service.list_reports({"origin": "plugins"}, ADMIN_CALLER))["items"]] == ["by-plugin"]
    rows = await h.service.list_definition_sources(ADMIN_CALLER)
    assert [(r["id"], r["reports"]) for r in rows] == [("code", 1), ("plugins", 1)]
    with pytest.raises(ReportError) as e:
        await h.service.reload_definition_source("plugins", ADMIN_CALLER)
    assert e.value.code == "not_reloadable"


def test_the_ids_of_sources_are_checked() -> None:
    for bad in ("code", "plugins", "Upper", "a:b", ""):
        with pytest.raises(ValueError):
            FilesSource(["x.json"], id=bad)
    assert FilesSource(["x.json"]).id == "files"


# ---------------------------------------------------------------------------------------------- plugin entry


def test_plugin_entry_settings_options_and_attention(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from qodalis_server import QdServerOptions, create_qd_server

    from qodalis_server_reports import plugin as entry

    data = tmp_path / "data"
    write(data / "defs" / "from-settings.json", definition("from-settings"))
    write(data / "bad" / "bad.json", "{")
    shared = ConfigurationSource({"k": definition("from-option")}, id="from-option")

    def configure(b: Any) -> None:
        b.add_plugin(entry, {"definitionDirectory": "defs", "definition_sources": [shared], "data_sources": {"x": lambda p, c: []}})

    result = create_qd_server(QdServerOptions(data_dir=str(data), configure=configure))
    with TestClient(result.app) as client:
        service = result.builder.plugin_services.get("reports")
        listed = {r["id"]: r for r in client.get("/api/v1/qd/reports").json()["items"]}
        assert listed["from-settings"]["originSource"] == "settings.directory" and listed["from-settings"]["originDetail"] == "from-settings.json"
        assert listed["from-option"]["originSource"] == "from-option"
        assert {s.key for s in entry.settings()} >= {"definitionFiles", "definitionDirectory", "definitionUrls", "definitionUrlToken", "definitionMode"}
        assert [i for i in asyncio.run(result.attention.get(refresh=True))["items"] if i["id"].startswith("reports.source")] == []
        # a source that fails later shows up in the server's attention list
        class Flaky:
            id = "flaky"
            fail = False

            async def load(self, ctx: Any) -> list:
                if Flaky.fail:
                    raise RuntimeError("store is down")
                return []

        flaky = Flaky()
        asyncio.run(service.add_definition_source_now(flaky))
        Flaky.fail = True
        with pytest.raises(ReportError):
            asyncio.run(service.reload_definition_source("flaky", ADMIN_CALLER))
        items = [i for i in asyncio.run(result.attention.get(refresh=True))["items"] if i["id"].startswith("reports.source")]
        assert [i["id"] for i in items] == ["reports.source:flaky"] and items[0]["level"] == "error"
        service.dispose()


def test_shared_sources_of_plugins_that_load_before_reports(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from qodalis_server import QdServerOptions, create_qd_server

    from qodalis_server_reports import REPORTS_SOURCES_PREFIX, plugin as entry
    from .test_reports_entry import placeholder_entry

    async def create(context: Any) -> Any:
        context.services.set(f"{REPORTS_SOURCES_PREFIX}jobs", ConfigurationSource({"k": definition("shared")}, id="shared"))
        return SimpleNamespace()

    def configure(b: Any) -> None:
        b.add_plugin(placeholder_entry("jobs", 10, create))
        b.add_plugin(entry, {"data_sources": {"x": lambda p, c: []}})

    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), configure=configure))
    with TestClient(result.app) as client:
        assert client.get("/api/v1/qd/reports/shared").json()["originSource"] == "shared"
        result.builder.plugin_services.get("reports").dispose()


async def test_origin_title_reserved_id_and_the_mcp_origin_filter(tmp_path: Path) -> None:
    class Titled:
        id = "mine"
        title = "My store"

        async def load(self, ctx: Any) -> list:
            return [definition("t1")]

    def configure(b: QdReportsBuilder, _e: Any) -> None:
        b.add_report(definition("by-code"))
        b.add_definition_source(Titled())

    h = build_plugin(str(tmp_path), configure=configure)
    await h.service.start()
    items = {i["id"]: i for i in (await h.service.list_reports({}, ADMIN_CALLER))["items"]}
    assert items["t1"]["originTitle"] == "My store" and items["by-code"]["originTitle"] == "code" and "originDetail" not in items["by-code"]
    assert (await h.service.get_report("t1", ADMIN_CALLER))["originTitle"] == "My store"
    assert "originTitle" not in await h.service.definition_json("t1", ADMIN_CALLER)
    with pytest.raises(ReportError) as e:
        await h.service.create_report(definition("definition-sources"), ADMIN_CALLER)
    assert e.value.extra["path"] == "id"
    tool = next(t for t in ReportsMcpToolProvider(h.service).get_tools(McpCallContext()) if t.name == "reports_list")
    result = await tool.call({"origin": "mine"}, McpCallContext())
    assert [i["id"] for i in result.structured["items"]] == ["t1"]
