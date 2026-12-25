"""Flow definition sources: files, directory, packages, code, seed mode, plugin-shared sources, errors, API, commands and settings
(ported from the Node reference ``flows-sources.test.ts``)."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Awaitable, Callable, Optional

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.mcp import McpCallContext
from qodalis_cli_flows import CliFlowsBuilder, FlowsCaller, MemoryFlowsStore, SYSTEM_CALLER
from qodalis_cli_flows.errors import FlowsError
from qodalis_cli_flows.sources import plugin_sources_from_services

from .flows_api_helpers import F, rig
from .test_definition_sources import FakeTimer


def put(directory: Any, rel: str, text: str) -> None:
    path = os.path.join(str(directory), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def doc(name: str, value: str = "1", extra: str = "") -> str:
    """A flow document: one ``set`` step whose value tells the versions apart."""
    return f"name: {name}\ntitle: {name} title\ntrigger:\n  type: manual\n{extra}steps:\n  - id: s\n    type: set\n    values:\n      v: \"{value}\"\n"


class FakeNotifications:
    def __init__(self) -> None:
        self.active: dict[str, dict[str, Any]] = {}
        self.notified: list[str] = []

    def notify(self, n: Any) -> Any:
        self.active[n["key"]] = n
        self.notified.append(n["key"])
        return n

    def resolve(self, key: str) -> bool:
        return self.active.pop(key, None) is not None

    def resolve_missing(self, prefix: str, keep: Any) -> int:
        kept = set(keep)
        gone = [k for k in self.active if k.startswith(prefix) and k not in kept]
        for k in gone:
            del self.active[k]
        return len(gone)

    def get(self, key: str) -> Any:
        return self.active.get(key)


class Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def publish(self, type: str, data: Any = None, audience: Any = None, *, options: Any = None) -> None:  # noqa: A002
        self.events.append((type, data))

    def subscribe(self, pattern: str, handler: Any, options: Any = None) -> Callable[[], None]:
        return lambda: None

    def subscribe_batch(self, pattern: str, handler: Any, options: Any = None) -> Callable[[], None]:
        return lambda: None

    def source_errors(self) -> list[Any]:
        return [d for t, d in self.events if t == "flow:source-error"]


class T:
    def __init__(self, plugin: Any, directory: str, notifications: FakeNotifications, bus: Bus, failure: Optional[BaseException]) -> None:
        self.plugin, self.dir, self.notifications, self.bus, self.failure = plugin, directory, notifications, bus, failure
        self.service = plugin.service
        self.sources = plugin.sources

    async def get(self, name: str) -> Any:
        return await self.service.get(SYSTEM_CALLER, name)

    async def missing_flow(self, name: str) -> bool:
        try:
            await self.get(name)
            return False
        except FlowsError:
            return True

    async def versions(self, name: str) -> list[int]:
        return [v["version"] for v in (await self.service.versions(SYSTEM_CALLER, name))["items"]]


_started: list[Any] = []


@pytest.fixture(autouse=True)
async def _cleanup():
    yield
    for plugin in _started:
        await plugin.dispose()
    _started.clear()


async def start(tmp_path: Any, configure: Optional[Callable[[CliFlowsBuilder, str], None]] = None, expect_failure: bool = False, state_dir: Optional[str] = None,
                store: Any = None, background: bool = False, debounce: float = 40) -> T:
    directory = str(tmp_path / "work")
    os.makedirs(directory, exist_ok=True)
    notifications, bus = FakeNotifications(), Bus()
    b = CliFlowsBuilder().use_memory().set_console_dir(False).set_notifications(lambda: notifications).set_event_bus(bus).set_source_debounce(debounce).background(background)
    if store is not None:
        b.use_store(store)
    if state_dir:
        b.state_dir(state_dir)
    if configure:
        configure(b, directory)
    plugin = b.build()
    _started.append(plugin)
    failure = None
    try:
        await plugin.start()
    except Exception as err:  # noqa: BLE001
        failure = err
        if not expect_failure:
            raise
    if expect_failure:
        assert failure is not None
    for _ in range(5):
        await asyncio.sleep(0)
    return T(plugin, directory, notifications, bus, failure)


async def wait_for(fn: Callable[[], Awaitable[None]], timeout: float = 4.0) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            await fn()
            return
        except AssertionError:
            if asyncio.get_running_loop().time() > end:
                raise
            await asyncio.sleep(0.02)


# -- files and directories -------------------------------------------------------------------------------------------------------

async def test_a_flow_yaml_in_the_directory_becomes_an_enabled_code_flow_with_its_origin(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "flows/hello.flow.yaml", doc("hello"))
        b.add_flow_directory("flows", base_dir=d, id="mine", title="My flows")

    t = await start(tmp_path, configure)
    flow = await t.get("hello")
    for k, v in {"origin": "code", "originSource": "mine", "originTitle": "My flows", "originDetail": "hello.flow.yaml", "enabled": True, "publishedVersion": 1, "missing": False,
                 "enabledBySource": False, "title": "hello title"}.items():
        assert flow[k] == v, k
    assert len(flow["contentHash"]) == 64
    listed = next(f for f in (await t.service.list(SYSTEM_CALLER, {}))["items"] if f["name"] == "hello")
    assert (listed["originSource"], listed["originTitle"], listed["originDetail"]) == ("mine", "My flows", "hello.flow.yaml")
    assert (await t.service.versions(SYSTEM_CALLER, "hello"))["items"][0]["note"] == "from hello.flow.yaml"


async def test_several_flows_in_one_file_a_flow_json_file_and_flow_yml_other_files_are_ignored(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "f/two.flow.yaml", f"{doc('one')}---\n{doc('two')}")
        put(d, "f/json.flow.json", json.dumps({"name": "jsoned", "trigger": {"type": "manual"}, "steps": [{"id": "s", "type": "set", "values": {"v": "1"}}]}))
        put(d, "f/yml.flow.yml", doc("ymled"))
        put(d, "f/notes.txt", "not a flow")
        put(d, "f/plain.yaml", doc("ignored"))
        b.add_flow_files(["f/*"], base_dir=d)

    t = await start(tmp_path, configure)
    assert sorted(f["name"] for f in (await t.service.list(SYSTEM_CALLER, {"size": "100"}))["items"]) == ["jsoned", "one", "two", "ymled"]
    assert (await t.get("two"))["originDetail"] == "f/two.flow.yaml"


async def test_changing_the_file_publishes_a_new_version_and_a_run_in_flight_keeps_the_old_one(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "w.flow.yaml", doc("w", "old"))
        b.add_flow_files(["w.flow.yaml"], base_dir=d, id="f")

    t = await start(tmp_path, configure)
    started = await t.service.start_run("w", {})
    put(t.dir, "w.flow.yaml", doc("w", "new"))
    await t.sources.reload("f")
    assert await t.versions("w") == [2, 1]
    t.plugin.worker.start()
    run = await t.service.wait_for_run(SYSTEM_CALLER, started["runId"], timeout_ms=15000, poll_ms=20)
    assert run["status"] == "completed" and run["flowVersion"] == 1 and run["state"]["vars"]["v"] == "old"
    later = await t.service.wait_for_run(SYSTEM_CALLER, (await t.service.start_run("w", {}))["runId"], timeout_ms=15000, poll_ms=20)
    assert later["flowVersion"] == 2 and later["state"]["vars"]["v"] == "new"


async def test_saving_the_same_content_makes_no_version_a_change_of_the_title_alone_does(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f")

    t = await start(tmp_path, configure)
    put(t.dir, "a.flow.yaml", f"# a comment\n{doc('a')}")
    await t.sources.reload("f")
    assert await t.versions("a") == [1]
    put(t.dir, "a.flow.yaml", doc("a").replace("a title", "new title"))
    await t.sources.reload("f")
    assert await t.versions("a") == [2, 1]
    assert (await t.get("a"))["title"] == "new title"


async def test_an_invalid_file_keeps_the_last_good_version_and_raises_one_notification_and_one_event_that_resolves_when_the_file_is_fixed(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        b.add_flow_files(["a.flow.yaml"], base_dir=d, id="files")

    t = await start(tmp_path, configure)
    put(t.dir, "a.flow.yaml", doc("a", "2").replace("type: set", "type: set\n    nope: 1"))
    with pytest.raises(FlowsError) as failure:
        await t.sources.reload("files")
    assert failure.value.status == 422 and failure.value.code == "source_error" and failure.value.details == {"source": "files"}
    import re

    assert re.match(r"^Flows: source files: a\.flow\.yaml: line \d+, column \d+: ", failure.value.message)
    with pytest.raises(FlowsError):
        await t.sources.reload("files")
    assert await t.versions("a") == [1]
    assert (await t.get("a"))["enabled"] is True
    assert t.notifications.notified == ["flows:source:files"]
    assert t.notifications.active["flows:source:files"]["message"] == failure.value.message
    await wait_for(lambda: _expect(t.bus.source_errors() == [{"source": "files", "message": failure.value.message, "startup": False}]))
    items = {i.id: i for i in await t.plugin.attention_providers[0].get()}
    assert items["flows.source:files"].level == "error" and items["flows.source:files"].source == "flows.source" and items["flows.source:files"].detail == failure.value.message
    put(t.dir, "a.flow.yaml", doc("a", "3"))
    await t.sources.reload("files")
    assert not t.notifications.active
    assert await t.versions("a") == [2, 1]
    assert "flows.source:files" not in {i.id for i in await t.plugin.attention_providers[0].get()}


async def _expect(condition: bool) -> None:
    assert condition


async def test_removing_the_file_disables_the_flow_and_marks_it_missing_its_runs_stay_it_comes_back_with_the_file(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        put(d, "b.flow.yaml", doc("b"))
        b.add_flow_files(["*.flow.yaml"], base_dir=d, id="g")

    t = await start(tmp_path, configure)
    t.plugin.worker.start()
    first = await t.service.wait_for_run(SYSTEM_CALLER, (await t.service.start_run("a", {}))["runId"], timeout_ms=15000, poll_ms=20)
    assert first["status"] == "completed"
    os.remove(os.path.join(t.dir, "a.flow.yaml"))
    await t.sources.reload("g")
    flow = await t.get("a")
    assert (flow["missing"], flow["enabled"], flow["origin"], flow["publishedVersion"]) == (True, False, "code", 1)
    assert (await t.get("b"))["missing"] is False
    assert (await t.service.run(SYSTEM_CALLER, first["id"]))["status"] == "completed"
    assert await t.versions("a") == [1]
    put(t.dir, "a.flow.yaml", doc("a"))
    await t.sources.reload("g")
    flow = await t.get("a")
    assert (flow["missing"], flow["enabled"], flow["publishedVersion"]) == (False, True, 1)


async def test_a_path_without_a_wildcard_must_exist_the_reload_fails_and_nothing_changes(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        put(d, "b.flow.yaml", doc("b"))
        b.add_flow_files(["a.flow.yaml", "b.flow.yaml"], base_dir=d, id="f")

    t = await start(tmp_path, configure)
    os.remove(os.path.join(t.dir, "a.flow.yaml"))
    with pytest.raises(FlowsError) as failure:
        await t.sources.reload("f")
    assert failure.value.code == "source_error"
    assert (await t.get("a"))["missing"] is False


async def test_a_flow_stored_by_an_earlier_run_that_the_source_no_longer_lists_is_marked_missing_at_startup(tmp_path):
    store = MemoryFlowsStore()
    d = str(tmp_path / "files")
    put(d, "a.flow.yaml", doc("a"))
    put(d, "b.flow.yaml", doc("b"))
    first = await start(tmp_path / "one", lambda b, _d: b.add_flow_files(["*.flow.yaml"], base_dir=d, id="g"), store=store)
    await first.sources.reload("g")
    os.remove(os.path.join(d, "a.flow.yaml"))
    second = await start(tmp_path / "two", lambda b, _d: b.add_flow_files(["*.flow.yaml"], base_dir=d, id="g"), store=store)
    assert (await second.get("a"))["missing"] is True and (await second.get("b"))["missing"] is False
    # a source taken out of the configuration: its flows are missing too
    third = await start(tmp_path / "three", store=store)
    assert (await third.get("b"))["missing"] is True


async def test_a_burst_of_saves_collapses_into_one_load_the_debounce(tmp_path):
    timer = FakeTimer()
    state = {"loads": 0, "value": "1", "emit": lambda: None}

    class Burst:
        id = "burst"

        async def load(self, ctx: Any) -> list[dict[str, str]]:
            state["loads"] += 1
            return [{"text": doc("burst", state["value"]), "detail": "burst.flow.yaml"}]

        def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
            state["emit"] = on_change
            return lambda: None

    t = await start(tmp_path, lambda b, _d: b.add_definition_source(Burst()).set_source_debounce(500).set_source_timer(timer))
    assert state["loads"] == 1
    state["value"] = "2"
    state["emit"]()
    await timer.advance(300)
    state["emit"]()
    await timer.advance(300)
    state["emit"]()
    await timer.advance(499)
    assert state["loads"] == 1
    await timer.advance(2)
    await wait_for(lambda: _expect_async(t.versions("burst"), [2, 1]))
    assert state["loads"] == 2


async def _expect_async(awaitable: Awaitable[Any], expected: Any) -> None:
    assert await awaitable == expected


async def test_watching_real_files_an_edit_is_picked_up_without_a_reload_call(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "w/a.flow.yaml", doc("a"))
        b.add_flow_directory("w", base_dir=d, id="dir", poll_ms=30)

    t = await start(tmp_path, configure)
    put(t.dir, "w/a.flow.yaml", doc("a", "2"))
    put(t.dir, "w/b.flow.yaml", doc("b"))

    async def check() -> None:
        assert await t.versions("a") == [2, 1]
        assert not await t.missing_flow("b")

    await wait_for(check, 6)


# -- code flows ------------------------------------------------------------------------------------------------------------------

async def test_add_flow_yaml_text_and_an_object_origin_code_source_code_not_reloadable(tmp_path):
    obj = {"name": "from-object", "trigger": {"type": "manual"}, "steps": [{"id": "s", "type": "set", "values": {"v": "1"}}]}
    t = await start(tmp_path, lambda b, _d: b.add_flow(doc("from-text")).add_flow(obj))
    flow = await t.get("from-text")
    assert (flow["origin"], flow["originSource"], flow["originTitle"], flow["originDetail"], flow["enabled"]) == ("code", "code", "code", None, True)
    assert (await t.get("from-object"))["originSource"] == "code"
    rows = t.service.list_sources(SYSTEM_CALLER)
    assert len(rows) == 1 and {k: rows[0][k] for k in ("id", "kind", "mode", "flows", "reloadable")} == {"id": "code", "kind": "code", "mode": "code", "flows": 2, "reloadable": False}
    with pytest.raises(FlowsError) as refused:
        await t.service.reload_source(SYSTEM_CALLER, "code")
    assert (refused.value.status, refused.value.code) == (409, "not_reloadable")


def test_editing_publishing_or_deleting_a_code_flow_answers_409_code_flow_duplicate_makes_an_editable_copy() -> None:
    with rig(configure=lambda b: b.add_flow(doc("locked"))) as r:
        flow = r.api("get", "/locked").json()
        put409 = r.api("put", "/locked", None, {"title": "x", "expectedRevision": flow["draftRevision"]})
        assert (put409.status_code, put409.json()["error"]) == (409, "code_flow")
        assert r.api("post", "/locked/publish", None, {}).json()["error"] == "code_flow"
        deleted = r.api("delete", "/locked")
        assert (deleted.status_code, deleted.json()["error"]) == (409, "code_flow")
        dup = r.api("post", "/locked/duplicate", None, {"name": "locked-copy"})
        assert dup.status_code == 201
        assert (dup.json()["origin"], dup.json()["originSource"], dup.json()["name"]) == ("ui", None, "locked-copy")
        assert r.api("put", "/locked-copy", None, {"title": "mine", "expectedRevision": dup.json()["draftRevision"]}).status_code == 200
        imported = r.api("post", "/import", None, {"yaml": doc("locked"), "overwrite": True})
        assert (imported.status_code, imported.json()["error"]) == (409, "code_flow")


def test_enable_and_disable_work_from_the_console_unless_the_document_has_an_enabled_key_which_then_decides() -> None:
    with rig(configure=lambda b: b.add_flow(doc("free")).add_flow(doc("fixed", "1", "enabled: false\n")).add_flow(doc("fixed-on", "1", "enabled: true\n"))) as r:
        def get(name: str) -> Any:
            return r.api("get", f"/{name}").json()

        assert (get("free")["enabled"], get("free")["enabledBySource"]) == (True, False)
        assert (get("fixed")["enabled"], get("fixed")["enabledBySource"], get("fixed")["publishedVersion"]) == (False, True, 1)
        assert (get("fixed-on")["enabled"], get("fixed-on")["enabledBySource"]) == (True, True)
        assert r.api("post", "/free/disable", None, {}).status_code == 200 and get("free")["enabled"] is False
        assert r.api("post", "/free/enable", None, {}).status_code == 200
        locked = r.api("post", "/fixed/enable", None, {})
        assert (locked.status_code, locked.json()["error"]) == (409, "code_flow")
        assert r.api("post", "/fixed-on/disable", None, {}).json()["error"] == "code_flow"


async def test_a_console_disable_survives_a_reload_of_an_unchanged_flow_and_a_changed_one_keeps_it(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f")

    t = await start(tmp_path, configure)
    await t.service.set_enabled(SYSTEM_CALLER, "a", False)
    await t.sources.reload("f")
    assert (await t.get("a"))["enabled"] is False
    put(t.dir, "a.flow.yaml", doc("a", "2"))
    await t.sources.reload("f")
    flow = await t.get("a")
    assert (flow["enabled"], flow["publishedVersion"]) == (False, 2)


# -- conflicts and errors --------------------------------------------------------------------------------------------------------

async def test_two_sources_with_one_flow_name_the_second_is_a_source_error_naming_both_code_and_a_source_too(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "one/a.flow.yaml", doc("same"))
        put(d, "two/b.flow.yaml", doc("same", "2"))
        put(d, "three/c.flow.yaml", doc("coded"))
        b.add_flow_files(["one/*.flow.yaml"], base_dir=d, id="one")
        b.add_flow_files(["two/*.flow.yaml"], base_dir=d, id="two", fail_on_error=False)
        b.add_flow(doc("coded"))
        b.add_flow_files(["three/*.flow.yaml"], base_dir=d, id="three", fail_on_error=False)

    t = await start(tmp_path, configure)
    rows = {r["id"]: r for r in t.service.list_sources(SYSTEM_CALLER)}
    assert rows["two"]["error"] == 'Flows: source two: two/b.flow.yaml: the name "same" is also defined by source one (one/a.flow.yaml)'
    assert rows["three"]["error"] == 'Flows: source three: three/c.flow.yaml: the name "coded" is also defined by code'
    assert "error" not in rows["one"]
    assert (await t.get("same"))["originSource"] == "one"
    await wait_for(lambda: _expect(sorted(e["source"] for e in t.bus.source_errors()) == ["three", "two"]))
    assert all(e["startup"] for e in t.bus.source_errors())


async def test_a_code_source_vs_a_flow_of_the_console_with_the_same_name_is_a_source_error(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("mine"))
        b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f", fail_on_error=False)

    t = await start(tmp_path, configure)
    await t.service.create(SYSTEM_CALLER, {"name": "ui-flow"})
    put(t.dir, "a.flow.yaml", f"{doc('mine')}---\n{doc('ui-flow')}")
    with pytest.raises(FlowsError) as failure:
        await t.sources.reload("f")
    assert failure.value.message == 'Flows: source f: a.flow.yaml: the name "ui-flow" is also used by a flow of the Console'
    assert (await t.get("ui-flow"))["origin"] == "ui"
    assert await t.versions("mine") == [1]


async def test_fail_on_error_at_startup_true_fails_the_start_with_the_message_false_goes_on_without_that_source(tmp_path):
    import re

    def strict_conf(b: CliFlowsBuilder, d: str) -> None:
        put(d, "bad.flow.yaml", "name: Bad Name!\n")
        b.add_flow_files(["bad.flow.yaml"], base_dir=d, id="strict")

    strict = await start(tmp_path / "s", strict_conf)
    assert re.match(r"^Flows: source strict: bad\.flow\.yaml: line 1, column \d+: ", next(r for r in strict.sources.list() if r["id"] == "strict")["error"])

    def lax_conf(b: CliFlowsBuilder, d: str) -> None:
        put(d, "bad.flow.yaml", "name: Bad Name!\n")
        put(d, "good.flow.yaml", doc("good"))
        b.add_flow_files(["bad.flow.yaml"], base_dir=d, id="lax", fail_on_error=False).add_flow_files(["good.flow.yaml"], base_dir=d, id="ok")

    lax = await start(tmp_path / "l", lax_conf)
    assert (await lax.get("good"))["enabled"] is True
    assert lax.notifications.notified == ["flows:source:lax"]
    await wait_for(lambda: _expect(len(lax.bus.source_errors()) == 1 and lax.bus.source_errors()[0]["source"] == "lax" and lax.bus.source_errors()[0]["startup"] is True))
    missing = await start(tmp_path / "m", lambda b, d: b.add_flow_files(["nope.flow.yaml"], base_dir=d, id="gone"), expect_failure=True)
    assert str(missing.failure) == "Flows: source gone: nope.flow.yaml: file not found"


async def test_the_error_message_has_the_line_and_column_of_the_fault(tmp_path):
    import re

    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "x/deep.flow.yaml", "name: ok\ntrigger:\n  type: manual\nsteps:\n  - id: a\n    type: set\n    values: 5\n")
        b.add_flow_directory("x", base_dir=d, id="dir")

    t = await start(tmp_path, configure)
    assert re.match(r"^Flows: source dir: deep\.flow\.yaml: line 7, column \d+: .+", next(r for r in t.sources.list() if r["id"] == "dir")["error"])


async def test_one_invalid_file_does_not_stop_the_plugin_the_valid_files_load_and_run_the_fault_is_reported_for_that_file(tmp_path):
    import re

    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "flows/a.flow.yaml", doc("a"))
        put(d, "flows/broken.flow.yaml", "name: Bad Name!\n")
        put(d, "flows/b.flow.yaml", doc("b"))
        b.add_flow_directory("flows", base_dir=d, id="mine")

    t = await start(tmp_path, configure, background=True)
    for name in ("a", "b"):
        assert (await t.get(name))["enabled"] is True
        run = await t.service.wait_for_run(SYSTEM_CALLER, (await t.service.start_run(name, {}))["runId"], timeout_ms=15000, poll_ms=20)
        assert run["status"] == "completed"
    row = next(r for r in t.sources.list() if r["id"] == "mine")
    assert row["flows"] == 2
    assert re.match(r"^Flows: source mine: broken\.flow\.yaml: line 1, column \d+: ", row["error"])
    assert [f["item"] for f in row["faults"]] == ["broken.flow.yaml"]
    assert t.notifications.notified == ["flows:source:mine"]
    assert [e["source"] for e in t.bus.source_errors()] == ["mine"] and t.bus.source_errors()[0]["startup"] is True
    put(t.dir, "flows/broken.flow.yaml", doc("broken"))
    await t.sources.reload("mine")
    row = next(r for r in t.sources.list() if r["id"] == "mine")
    assert row["flows"] == 3 and "error" not in row and "faults" not in row


async def test_a_reload_that_brings_a_bad_file_in_keeps_the_other_flows_and_the_good_version_of_the_file_that_went_bad(tmp_path):
    import re

    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "flows/a.flow.yaml", doc("a"))
        put(d, "flows/b.flow.yaml", doc("b"))
        b.add_flow_directory("flows", base_dir=d, id="mine")

    t = await start(tmp_path, configure)
    put(t.dir, "flows/a.flow.yaml", doc("a", "2").replace("type: set", "type: set\n    nope: 1"))
    put(t.dir, "flows/b.flow.yaml", doc("b", "2"))
    put(t.dir, "flows/c.flow.yaml", doc("c"))
    with pytest.raises(Exception, match=r"^Flows: source mine: a\.flow\.yaml: ") as raised:
        await t.sources.reload("mine")
    assert await t.versions("a") == [1]
    assert await t.versions("b") == [2, 1]
    assert (await t.get("c"))["enabled"] is True
    assert (await t.get("a"))["missing"] is False
    row = next(r for r in t.sources.list() if r["id"] == "mine")
    assert row["flows"] == 3 and row["error"] == str(raised.value)


async def test_several_bad_files_the_first_is_told_with_the_count_of_the_others_a_name_used_twice_drops_the_second_file_only(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "flows/1.flow.yaml", "name: Bad One!\n")
        put(d, "flows/2.flow.yaml", "name: Bad Two!\n")
        put(d, "flows/3.flow.yaml", doc("same"))
        put(d, "flows/4.flow.yaml", doc("same", "2"))
        b.add_flow_directory("flows", base_dir=d, id="mine")

    t = await start(tmp_path, configure)
    row = next(r for r in t.sources.list() if r["id"] == "mine")
    assert row["flows"] == 1 and row["error"].endswith("(and 2 more faulty items)")
    assert (await t.get("same"))["enabled"] is True


def test_a_source_whose_id_is_reserved_or_taken_is_refused_at_once() -> None:
    class Empty:
        def __init__(self, id: str) -> None:  # noqa: A002
            self.id = id

        async def load(self, ctx: Any) -> list:
            return []

    with pytest.raises(ValueError, match="reserved"):
        CliFlowsBuilder().add_definition_source(Empty("code"))
    b = CliFlowsBuilder().use_memory().set_console_dir(False).add_definition_source(Empty("x")).add_definition_source(Empty("x"))
    with pytest.raises(ValueError, match="already taken"):
        b.build()


# -- seed sources ----------------------------------------------------------------------------------------------------------------

async def test_a_seed_source_imports_a_flow_once_and_leaves_later_edits_alone_a_deleted_seed_is_not_recreated(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "s.flow.yaml", doc("seeded"))
        b.add_flow_files(["s.flow.yaml"], base_dir=d, id="seed", title="Seeds", mode="seed")

    t = await start(tmp_path, configure)
    flow = await t.get("seeded")
    for k, v in {"origin": "ui", "originSource": "seed", "originTitle": "Seeds", "originDetail": "s.flow.yaml", "publishedVersion": None, "enabled": False}.items():
        assert flow[k] == v, k
    await t.service.save_draft(SYSTEM_CALLER, "seeded", {"title": "edited", "expectedRevision": flow["draftRevision"]})
    put(t.dir, "s.flow.yaml", doc("seeded", "2").replace("seeded title", "from file"))
    await t.sources.reload("seed")
    assert (await t.get("seeded"))["title"] == "edited"
    await t.service.remove(SYSTEM_CALLER, "seeded")
    await t.sources.reload("seed")
    assert await t.missing_flow("seeded")
    row = t.service.list_sources(SYSTEM_CALLER)[1]
    assert (row["id"], row["mode"], row["flows"]) == ("seed", "seed", 1)


async def test_a_seeded_flow_the_document_marks_enabled_is_published_and_enabled_once_a_seed_name_owned_by_code_is_skipped(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "s.flow.yaml", f"{doc('on', '1', 'enabled: true\n')}---\n{doc('taken')}")
        b.add_flow(doc("taken", "9"))
        b.add_flow_files(["s.flow.yaml"], base_dir=d, id="seed", mode="seed")

    t = await start(tmp_path, configure)
    on = await t.get("on")
    assert (on["origin"], on["enabled"], on["publishedVersion"]) == ("ui", True, 1)
    taken = await t.get("taken")
    assert (taken["origin"], taken["originSource"]) == ("code", "code")


async def test_the_seeded_names_are_kept_in_the_state_directory_with_a_database_store(tmp_path):
    class SqlKind(MemoryFlowsStore):
        kind = "sql"

    state = str(tmp_path / "state")
    store = SqlKind()
    d = str(tmp_path / "defs")
    put(d, "s.flow.yaml", doc("once"))

    def configure(b: CliFlowsBuilder, _d: str) -> None:
        b.add_flow_files(["s.flow.yaml"], base_dir=d, id="seed", mode="seed")

    first = await start(tmp_path / "one", configure, state_dir=state, store=store)
    assert (await first.get("once"))["origin"] == "ui"
    await first.service.remove(SYSTEM_CALLER, "once")
    second = await start(tmp_path / "two", configure, state_dir=state, store=store)
    assert await second.missing_flow("once")
    with open(os.path.join(state, "seeded.json"), encoding="utf-8") as f:
        assert json.load(f) == {"seeded:seed": ["once"]}


# -- plugin sources and packages -------------------------------------------------------------------------------------------------

class FakeServices:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        return self.values.get(name)

    def set(self, name: str, value: Any) -> None:
        self.values[name] = value

    def has(self, name: str) -> bool:
        return self.values.get(name) is not None

    def names(self, prefix: str = "") -> list[str]:
        return [k for k, v in self.values.items() if k.startswith(prefix) and v is not None]


async def test_a_source_shared_by_another_plugin_is_loaded_also_when_the_plugin_mounts_later(tmp_path):
    services = FakeServices()

    class Shared:
        id, title = "shared", "Shared"

        async def load(self, ctx: Any) -> list[dict[str, str]]:
            return [{"text": doc("shared-flow"), "detail": "shared.yaml"}]

    services.set("flows.definitionSources:acme", Shared())
    t = await start(tmp_path, lambda b, _d: b.set_plugin_definition_sources(plugin_sources_from_services(services)), background=True)
    flow = await t.get("shared-flow")
    assert (flow["originSource"], flow["originTitle"], flow["origin"]) == ("shared", "Shared", "code")
    await asyncio.sleep(0.03)

    class Later:
        id = "later"

        async def load(self, ctx: Any) -> list[dict[str, Any]]:
            return [{"definition": {"name": "later-flow", "trigger": {"type": "manual"}, "steps": [{"id": "s", "type": "set", "values": {"v": "1"}}]}, "detail": "later"}]

    # a function-valued service that comes later
    services.set("flows.definitionSources:later", lambda: [Later()])
    t.plugin.plugins_changed()
    await wait_for(lambda: _not_missing(t, "later-flow"))
    # the plugin goes away: its flows are missing
    services.set("flows.definitionSources:later", None)
    t.plugin.plugins_changed()

    async def gone() -> None:
        assert (await t.get("later-flow"))["missing"] is True

    await wait_for(gone)


async def _not_missing(t: T, name: str) -> None:
    assert not await t.missing_flow(name)


async def test_a_packages_flows_folder_is_loaded_by_add_package_flows(tmp_path):
    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "pkg/flows/p.flow.yaml", doc("from-pkg"))
        put(d, "pkg/README.md", "x")
        put(d, "plain/q.flow.yaml", doc("from-plain"))
        b.add_package_flows(os.path.join(d, "pkg")).add_package_flows(os.path.join(d, "plain"))

    t = await start(tmp_path, configure)
    flow = await t.get("from-pkg")
    assert (flow["originSource"], flow["originDetail"], flow["origin"]) == ("embedded.pkg", "p.flow.yaml", "code")
    assert (await t.get("from-plain"))["originSource"] == "embedded.plain"
    missing = await start(tmp_path / "m", lambda b, _d: b.add_package_flows("no_such_package_flows_xyz"), expect_failure=True)
    assert str(missing.failure) == "Flows: source embedded.no_such_package_flows_xyz: no_such_package_flows_xyz: the package is not installed"


async def test_an_installed_python_package_with_a_flows_folder(tmp_path):
    import sys

    root = str(tmp_path / "site")
    put(root, "acme_flows_pack/__init__.py", "")
    put(root, "acme_flows_pack/flows/x.flow.yaml", doc("packed"))
    sys.path.insert(0, root)
    try:
        t = await start(tmp_path, lambda b, _d: b.add_package_flows("acme_flows_pack", "flows"))
        assert (await t.get("packed"))["originSource"] == "embedded.acme_flows_pack"
    finally:
        sys.path.remove(root)
        sys.modules.pop("acme_flows_pack", None)


# -- API, commands and MCP -------------------------------------------------------------------------------------------------------

def test_get_sources_rows_and_post_reload_both_need_flows_admin(tmp_path) -> None:
    d = str(tmp_path)
    put(d, "a.flow.yaml", doc("a"))
    with rig(configure=lambda b: b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f", title="Files")) as r:
        rows = r.api("get", "/sources").json()
        assert [x["id"] for x in rows] == ["code", "f"]
        f = rows[1]
        assert (f["id"], f["title"], f["kind"], f["mode"], f["flows"], f["reloadable"]) == ("f", "Files", "files", "code", 1, True) and f["lastLoadedAt"]
        reloaded = r.api("post", "/sources/f/reload", None, {})
        assert reloaded.status_code == 200 and reloaded.json()["id"] == "f" and reloaded.json()["flows"] == 1
        assert r.api("post", "/sources/ghost/reload", None, {}).status_code == 404
        reader = FlowsCaller(can=lambda p: p == "flows:read", user_name="ann")
        with pytest.raises(FlowsError, match="flows:admin"):
            r.flows.service.list_sources(reader)

        async def denied() -> None:
            await r.flows.service.reload_source(reader, "f")

        with pytest.raises(FlowsError) as err:
            r.client.portal.call(denied)
        assert err.value.status == 403
        put(d, "a.flow.yaml", "name: ???\n")
        bad = r.api("post", "/sources/f/reload", None, {})
        assert bad.status_code == 422
        assert bad.json()["error"] == "source_error" and bad.json()["source"] == "f"


async def test_the_reload_is_audited_as_flows_source_reload(tmp_path):
    entries: list[Any] = []

    async def audit(entry: Any) -> None:
        entries.append(entry)

    def configure(b: CliFlowsBuilder, d: str) -> None:
        put(d, "a.flow.yaml", doc("a"))
        b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f").set_audit(audit)

    t = await start(tmp_path, configure)
    await t.service.reload_source(SYSTEM_CALLER, "f")
    assert "flows.source.reload" in [e["event"] for e in entries]


def test_flows_sources_and_flows_sources_reload_id_terminal_flows_sources_mcp(tmp_path) -> None:
    import re

    from .command_helpers import run_command

    d = str(tmp_path)
    put(d, "a.flow.yaml", doc("a"))
    with rig(configure=lambda b: b.add_flow_files(["a.flow.yaml"], base_dir=d, id="f"), mcp=True) as r:
        listed = run_command(r.client, r.cli, "flows sources").plain
        assert "code" in listed and re.search(r"f\s*\|\s*files\s*\|\s*files\s*\|\s*code\s*\|\s*1", listed), listed
        assert "Source f reloaded: 1 flow(s)." in run_command(r.client, r.cli, "flows sources reload f").plain
        tool = next(t for t in r.flows.mcp_providers[0].get_tools(McpCallContext()) if t.name == "flows_sources")
        assert tool.required_permissions == ["flows:admin"]

        async def call() -> Any:
            return await tool.call({}, McpCallContext())

        result = r.client.portal.call(call)
        assert not result.is_error and "f (files, code): 1 flow(s)" in result.text


# -- settings (plugin entry) -----------------------------------------------------------------------------------------------------

def _entry_server(tmp_path: Any, **options: Any) -> Any:
    from qodalis_cli_flows import plugin as flows_entry

    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=lambda b: b.add_plugin(flows_entry, options)))


def test_definition_files_and_directory_relative_to_the_data_directory_mode_rebuilt_live_when_a_setting_changes(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from .command_helpers import run_command

    result = _entry_server(tmp_path)
    with TestClient(result.app) as client:
        data = str(tmp_path / "data")
        names = lambda: sorted(f["name"] for f in client.get(f"{F}?size=100").json()["items"])  # noqa: E731
        assert names() == []
        put(data, "defs/a.flow.yaml", doc("a"))
        put(data, "drop/b.flow.yaml", doc("b"))
        run_command(client, result, "config set flows.settings.definitionFiles defs/*.flow.yaml")
        _eventually(lambda: names() == ["a"])
        a = client.get(f"{F}/a").json()
        assert (a["origin"], a["originSource"], a["originDetail"]) == ("code", "settings.files", "defs/a.flow.yaml")
        run_command(client, result, "config set flows.settings.definitionDirectory drop")
        _eventually(lambda: names() == ["a", "b"])
        run_command(client, result, "config set flows.settings.definitionMode seed")
        _eventually(lambda: client.get(f"{F}/b").json()["origin"] == "ui")
        assert [s["id"] for s in client.get(f"{F}/sources").json()] == ["code", "settings.files", "settings.directory"]


def _eventually(condition: Callable[[], bool], seconds: float = 8.0) -> None:
    import time

    end = time.time() + seconds
    while not condition():
        assert time.time() < end, "the condition did not come true"
        time.sleep(0.03)


def test_a_bad_file_named_by_a_setting_does_not_stop_the_server_from_starting(tmp_path) -> None:
    import re

    from fastapi.testclient import TestClient

    put(str(tmp_path / "data"), "defs/bad.flow.yaml", "name: Bad Name!\n")
    result = _entry_server(tmp_path, definitionFiles=["defs/bad.flow.yaml"])
    with TestClient(result.app) as client:
        state = next(s.to_dict() for s in result.server_plugins.states() if s.name == "flows")
        assert state["status"] == "loaded"
        row = next(r for r in client.get(f"{F}/sources").json() if r["id"] == "settings.files")
        assert re.match(r"^Flows: source settings\.files: defs/bad\.flow\.yaml: line 1", row["error"])
