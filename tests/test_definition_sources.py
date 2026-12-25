"""The shared definition source machinery of the abstractions: file helpers and DefinitionSourceSync (diffing, debounce, errors, fail_on_error)
(ported from the Node reference ``definition-sources.test.ts``)."""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import dataclass
from typing import Any, Callable, Optional

import pytest

from qodalis_cli_server_abstractions import (
    DefinitionLoadContext,
    DefinitionReloadError,
    DefinitionSourceError,
    DefinitionSourceNotFoundError,
    DefinitionSourceSync,
    FileItem,
    ResolvedDefinition,
    directory_source,
    files_source,
    package_source,
    sanitize_source_id,
)
from qodalis_cli_server_abstractions.definitions import glob_regexp

EXT = [".flow.yaml", ".flow.yml", ".flow.json"]
CTX = DefinitionLoadContext(logger=None)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def put(directory: Any, rel: str, text: str) -> None:
    path = os.path.join(str(directory), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


async def _settle() -> None:
    """Lets the loop and the threads the polls use finish."""
    for _ in range(30):
        await asyncio.sleep(0)
    await asyncio.sleep(0.02)


class FakeTimer:
    """Timers that only fire when the test moves the clock."""

    def __init__(self) -> None:
        self.now = 0.0
        self.pending: dict[int, tuple[float, Callable[[], Any]]] = {}
        self._next = 1

    def set(self, callback: Callable[[], Any], ms: float) -> int:
        handle = self._next
        self._next += 1
        self.pending[handle] = (self.now + ms, callback)
        return handle

    def clear(self, handle: Any) -> None:
        self.pending.pop(handle, None)

    async def advance(self, ms: float) -> None:
        target = self.now + ms
        while True:
            due = sorted((t, h) for h, (t, _) in self.pending.items() if t <= target)
            if not due:
                break
            t, h = due[0]
            self.now = t
            _, callback = self.pending.pop(h)
            callback()
            await _settle()
        self.now = target
        await _settle()


# -- file sources ---------------------------------------------------------------------------------------------------------------

async def details(source: Any) -> list[str]:
    return [i.detail for i in await source.load(CTX)]


async def test_files_source_reads_paths_and_globs_by_extension_sorted_bom_removed_detail_relative_to_base_dir(tmp_path):
    put(tmp_path, "a.flow.yaml", "﻿name: a")
    put(tmp_path, "sub/b.flow.json", '{"name":"b"}')
    put(tmp_path, "sub/deep/c.flow.yml", "name: c")
    put(tmp_path, "sub/skip.txt", "no")
    put(tmp_path, "sub/other.yaml", "no")

    def read(patterns: list[str]) -> Any:
        return details(files_source(patterns, EXT, base_dir=str(tmp_path)))

    assert await read(["a.flow.yaml"]) == ["a.flow.yaml"]
    assert await read(["sub/*"]) == ["sub/b.flow.json"]
    assert await read(["**/*"]) == ["a.flow.yaml", "sub/b.flow.json", "sub/deep/c.flow.yml"]
    assert await read(["sub/**"]) == ["sub/b.flow.json", "sub/deep/c.flow.yml"]
    assert await read(["nothing/*.flow.yaml"]) == []
    first = (await files_source(["a.flow.yaml"], EXT, base_dir=str(tmp_path)).load(CTX))[0]
    assert first.text == "name: a"
    with pytest.raises(DefinitionSourceError) as missing:
        await files_source(["missing.flow.yaml"], EXT, base_dir=str(tmp_path)).load(CTX)
    assert (missing.value.detail, missing.value.reason) == ("missing.flow.yaml", "file not found")
    with pytest.raises(DefinitionSourceError):
        await files_source(["sub"], EXT, base_dir=str(tmp_path)).load(CTX)


async def test_directory_source_reads_one_level_or_recursively_the_directory_must_exist_detail_is_relative_to_it(tmp_path):
    put(tmp_path, "flows/a.flow.yaml", "a")
    put(tmp_path, "flows/more/b.flow.yaml", "b")
    assert await details(directory_source("flows", EXT, base_dir=str(tmp_path), recursive=False)) == ["a.flow.yaml"]
    assert await details(directory_source("flows", EXT, base_dir=str(tmp_path), recursive=True)) == ["a.flow.yaml", "more/b.flow.yaml"]
    with pytest.raises(DefinitionSourceError) as err:
        await directory_source("nope", EXT, base_dir=str(tmp_path)).load(CTX)
    assert err.value.reason == "directory not found"


async def test_package_source_reads_the_folder_of_a_directory_its_sub_folder_when_there_is_one_and_fails_on_a_missing_package(tmp_path):
    put(tmp_path, "pkg/flows/a.flow.yaml", "a")
    put(tmp_path, "plain/b.flow.yaml", "b")
    assert await details(package_source(str(tmp_path / "pkg"), "flows", EXT)) == ["a.flow.yaml"]
    assert await details(package_source(str(tmp_path / "plain"), "flows", EXT)) == ["b.flow.yaml"]
    with pytest.raises(DefinitionSourceError) as err:
        await package_source("no_such_package_xyz", "flows", EXT).load(CTX)
    assert err.value.reason == "the package is not installed"
    assert package_source(str(tmp_path / "pkg"), "flows", EXT).id == "embedded.pkg"
    assert package_source("@scope/pkg", "flows", EXT).id == "embedded.scope-pkg"


async def test_package_source_reads_an_installed_python_package(tmp_path):
    put(tmp_path, "fake_flows_pkg/__init__.py", "")
    put(tmp_path, "fake_flows_pkg/flows/x.flow.yaml", "x")
    assert await details(package_source("fake_flows_pkg", "flows", EXT, resolve_from=str(tmp_path))) == ["x.flow.yaml"]


def test_ids_titles_and_options_sanitize_source_id_and_glob_regexp():
    assert files_source(["x"], EXT).id == "files"
    s = files_source(["x"], EXT, id="mine", title="Mine", mode="seed", fail_on_error=False)
    assert (s.id, s.title, s.mode, s.fail_on_error) == ("mine", "Mine", "seed", False)
    assert sanitize_source_id("@A/B c") == "a-b-c"
    assert sanitize_source_id("###") == "source"
    assert glob_regexp("/a/**/b/*.x").match("/a/b/c.x")
    assert glob_regexp("/a/**/b/*.x").match("/a/q/r/b/c.x")
    assert not glob_regexp("/a/*.x").match("/a/q/c.x")


async def test_the_file_source_watch_signals_a_change_by_polling_through_the_timer(tmp_path):
    put(tmp_path, "a.flow.yaml", "one")
    timer = FakeTimer()
    source = files_source(["*.flow.yaml"], EXT, base_dir=str(tmp_path), poll_ms=100, timer=timer)
    seen: list[int] = []
    stop = source.watch(lambda: seen.append(1))
    await timer.advance(300)
    assert seen == []
    put(tmp_path, "b.flow.yaml", "two")
    await timer.advance(100)
    assert seen == [1]
    stop()
    put(tmp_path, "c.flow.yaml", "three")
    await timer.advance(500)
    assert seen == [1]


async def test_the_watch_ignores_files_the_patterns_cannot_match_and_does_not_follow_symlinked_directories(tmp_path):
    import os
    import threading

    put(tmp_path, "flows/a.flow.yaml", "one")
    os.symlink(str(tmp_path), str(tmp_path / "flows" / "loop"), target_is_directory=True)
    timer = FakeTimer()
    source = files_source(["flows/**/*.flow.yaml"], EXT, base_dir=str(tmp_path), poll_ms=100, timer=timer)
    seen: list[int] = []
    stop = source.watch(lambda: seen.append(1))
    await timer.advance(200)
    put(tmp_path, "flows/data.sqlite", "db")  # not a definition file
    put(tmp_path, "elsewhere/b.flow.yaml", "two")  # outside the pattern's root
    await timer.advance(300)
    assert seen == []
    put(tmp_path, "flows/c.flow.yaml", "three")
    await timer.advance(100)
    assert seen == [1]
    stop()


async def test_the_watch_reads_the_tree_in_a_thread_not_on_the_event_loop(tmp_path):
    import threading
    from qodalis_cli_server_abstractions.definitions import definition_sources as mod

    put(tmp_path, "a.flow.yaml", "one")
    threads: list[int] = []
    real = mod._walk_files

    def spy(*args: Any, **kwargs: Any) -> None:
        threads.append(threading.get_ident())
        real(*args, **kwargs)

    mod._walk_files = spy
    try:
        timer = FakeTimer()
        stop = directory_source(".", EXT, base_dir=str(tmp_path), poll_ms=100, timer=timer).watch(lambda: None)
        await timer.advance(300)
        stop()
    finally:
        mod._walk_files = real
    assert threads and threading.get_ident() not in threads


# -- DefinitionSourceSync -------------------------------------------------------------------------------------------------------

@dataclass
class Item:
    key: str
    body: str
    detail: str


class ListSource:
    def __init__(self, id: str, state: dict[str, Any], **over: Any) -> None:  # noqa: A002
        self.id = id
        self.state = state
        self.handlers: list[Callable[[], None]] = []
        for k, v in over.items():
            setattr(self, k, v)

    async def load(self, ctx: Any) -> Any:
        if self.state.get("fail"):
            raise self.state["fail"]
        return self.state["items"]

    def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
        self.handlers.append(on_change)
        return lambda: self.handlers.remove(on_change) if on_change in self.handlers else None

    def emit(self) -> None:
        for h in list(self.handlers):
            h()

    def watching(self) -> int:
        return len(self.handlers)


class Harness:
    def __init__(self, debounce: Optional[float] = None, timer: Any = None) -> None:
        self.applied: list[dict[str, Any]] = []
        self.errors: list[dict[str, Any]] = []
        self.recovered: list[str] = []
        self.warnings: list[str] = []

        class Logger:
            def warning(_self, m: str) -> None:  # noqa: N805
                self.warnings.append(m)

            def info(_self, m: str) -> None:  # noqa: N805
                pass

        def resolve(context: dict[str, Any]) -> list[ResolvedDefinition]:
            out = []
            for i in context["items"]:
                if i.body == "BAD":
                    raise DefinitionSourceError(i.detail, "line 3, column 1", "bad content")
                other = context["owner_of"](i.key)
                if other and context["source"].mode == "code":
                    detail = f" ({other['detail']})" if other.get("detail") else ""
                    raise DefinitionSourceError(i.detail, "", f'"{i.key}" is also defined by source {other["source"]}{detail}')
                out.append(ResolvedDefinition(i.key, sha(i.body), i.body, i.detail))
            return out

        self.sync = DefinitionSourceSync("Flows", resolve, lambda c: self.applied.append({"source": c["source"].id, "startup": c["startup"], "diff": c["diff"]}),
                                         on_error=self.errors.append, on_recovered=lambda e: self.recovered.append(e["source"]), logger=Logger(),
                                         reserved_ids=["code"], watch_debounce_ms=debounce, timer=timer)


def items(*rows: tuple[str, str, str]) -> list[Item]:
    return [Item(*r) for r in rows]


async def test_diffs_each_load_against_the_previous_one_by_key_and_content_hash():
    h = Harness()
    state = {"items": items(("a", "1", "a.yaml"), ("b", "1", "b.yaml"))}
    h.sync.add(ListSource("s", state))
    await h.sync.start()
    assert [d.key for d in h.applied[0]["diff"].added] == ["a", "b"] and h.applied[0]["startup"] is True
    state["items"] = items(("a", "1", "a.yaml"), ("b", "2", "b.yaml"), ("c", "1", "c.yaml"))
    await h.sync.reload("s")
    assert h.applied[1]["diff"].unchanged == 1
    assert [d.key for d in h.applied[1]["diff"].changed] == ["b"] and [d.key for d in h.applied[1]["diff"].added] == ["c"] and h.applied[1]["startup"] is False
    state["items"] = items(("c", "1", "c.yaml"))
    await h.sync.reload("s")
    assert [d.key for d in h.applied[2]["diff"].removed] == ["a", "b"]
    s = h.sync.get("s")
    assert (s.id, s.title, s.kind, s.mode, s.count, s.reloadable) == ("s", "s", "custom", "code", 1, True) and s.last_loaded_at
    assert [d.key for d in h.sync.definitions_of("s")] == ["c"]
    h.sync.dispose()


async def test_a_reload_error_keeps_the_previous_set_is_reported_once_per_distinct_message_and_the_next_good_load_recovers():
    h = Harness()
    state: dict[str, Any] = {"items": items(("a", "1", "a.yaml"))}
    h.sync.add(ListSource("s", state))
    await h.sync.start()
    state["items"] = items(("a", "BAD", "a.yaml"))
    with pytest.raises(DefinitionReloadError) as failure:
        await h.sync.reload("s")
    assert str(failure.value) == "Flows: source s: a.yaml: line 3, column 1: bad content"
    with pytest.raises(DefinitionReloadError):
        await h.sync.reload("s")
    assert h.errors == [{"source": "s", "message": "Flows: source s: a.yaml: line 3, column 1: bad content", "startup": False}]
    assert h.warnings == ["Flows: source s: a.yaml: line 3, column 1: bad content"]
    assert [d.value for d in h.sync.definitions_of("s")] == ["1"]
    assert "bad content" in h.sync.get("s").error
    assert [e["source"] for e in h.sync.errors()] == ["s"]
    assert len(h.applied) == 1
    state["items"] = items(("a", "2", "a.yaml"))
    await h.sync.reload("s")
    assert h.recovered == ["s"] and h.sync.get("s").error is None and h.sync.errors() == []
    state["fail"] = RuntimeError("disk gone")
    with pytest.raises(DefinitionReloadError, match="Flows: source s: disk gone"):
        await h.sync.reload("s")


async def test_fail_on_error_at_startup_true_throws_false_records_it_and_goes_on_a_late_source_never_throws():
    strict = Harness()
    strict.sync.add(ListSource("s", {"items": [], "fail": DefinitionSourceError("x.yaml", "", "unreadable")}))
    with pytest.raises(RuntimeError, match="Flows: source s: x.yaml: unreadable"):
        await strict.sync.start()
    lax = Harness()
    lax.sync.add(ListSource("s", {"items": [], "fail": DefinitionSourceError("x.yaml", "", "unreadable")}, fail_on_error=False))
    lax.sync.add(ListSource("ok", {"items": items(("a", "1", "a"))}))
    await lax.sync.start()
    assert lax.errors == [{"source": "s", "message": "Flows: source s: x.yaml: unreadable", "startup": True}]
    assert lax.sync.get("ok").count == 1
    await lax.sync.add_late(ListSource("late", {"items": [], "fail": RuntimeError("nope")}))
    assert "nope" in lax.sync.get("late").error
    lax.sync.dispose()


async def test_conflicts_a_key_owned_by_another_code_source_is_a_fault_a_seed_source_is_not_a_code_owner_reserved_and_duplicate_ids_are_refused():
    h = Harness()
    h.sync.add(ListSource("one", {"items": items(("a", "1", "one.yaml"))}))
    h.sync.add(ListSource("two", {"items": items(("a", "2", "two.yaml"))}, fail_on_error=False))
    h.sync.add(ListSource("seeds", {"items": items(("a", "3", "seed.yaml"))}, mode="seed"))
    await h.sync.start()
    assert h.errors == [{"source": "two", "message": 'Flows: source two: two.yaml: "a" is also defined by source one (one.yaml)', "startup": True}]
    assert h.sync.get("seeds").count == 1
    assert h.sync.owner_of("a") == {"source": "one", "detail": "one.yaml"}
    assert h.sync.owner_of("a", "one") is None
    with pytest.raises(ValueError, match="already taken"):
        h.sync.add(ListSource("one", {"items": []}))
    with pytest.raises(ValueError, match="already taken"):
        h.sync.add(ListSource("code", {"items": []}))
    with pytest.raises(ValueError, match="needs an id"):
        h.sync.add(ListSource("Bad Id", {"items": []}))
    with pytest.raises(ValueError, match="unknown mode"):
        h.sync.add(ListSource("x", {"items": []}, mode="nope"))
    with pytest.raises(DefinitionSourceNotFoundError):
        await h.sync.reload("ghost")
    dup = Harness()
    dup.sync.add(ListSource("d", {"items": items(("a", "1", "x.yaml"), ("a", "2", "y.yaml"))}))
    with pytest.raises(RuntimeError, match=r'Flows: source d: y.yaml: duplicate "a" \(also in x.yaml\)'):
        await dup.sync.start()


async def test_a_failing_apply_is_a_failed_load_the_previous_set_stays():
    fail = {"on": False}

    def apply(context: dict[str, Any]) -> None:
        if fail["on"]:
            raise RuntimeError("store is down")

    sync = DefinitionSourceSync("Flows", lambda c: [ResolvedDefinition(i.key, sha(i.body), i.body, i.detail) for i in c["items"]], apply)
    state = {"items": items(("a", "1", "a"))}
    sync.add(ListSource("s", state))
    await sync.start()
    state["items"] = items(("a", "2", "a"))
    fail["on"] = True
    with pytest.raises(DefinitionReloadError, match="store is down"):
        await sync.reload("s")
    assert sync.definitions_of("s")[0].value == "1"


async def test_the_debounce_collapses_a_burst_of_change_signals_into_one_load_dispose_and_remove_group_stop_watching():
    timer = FakeTimer()
    h = Harness(debounce=500, timer=timer)
    state = {"items": items(("a", "1", "a"))}
    source = ListSource("s", state)
    h.sync.add(source)
    await h.sync.start()
    assert len(h.applied) == 1
    state["items"] = items(("a", "2", "a"))
    source.emit()
    await timer.advance(300)
    source.emit()
    await timer.advance(300)
    source.emit()
    await timer.advance(499)
    assert len(h.applied) == 1
    await timer.advance(2)
    assert len(h.applied) == 2 and [d.key for d in h.applied[1]["diff"].changed] == ["a"]
    grouped = ListSource("g", {"items": items(("z", "1", "z"))})
    await h.sync.add_late(grouped, "plugin-x")
    assert grouped.watching() == 1
    await h.sync.remove_group("plugin-x")
    assert grouped.watching() == 0 and not h.sync.has("g")
    h.sync.dispose()
    assert source.watching() == 0


async def test_a_change_signalled_during_the_first_load_is_not_missed_exactly_one_extra_load_and_it_sees_the_change():
    timer = FakeTimer()
    h = Harness(debounce=500, timer=timer)
    state = {"items": items(("a", "1", "a"))}
    loads = {"n": 0}
    gate = asyncio.Event()

    class Slow(ListSource):
        async def load(self, ctx: Any) -> Any:
            loads["n"] += 1
            seen = self.state["items"]
            # The first load is slow and has read the old content when the file changes under it
            if loads["n"] == 1:
                await gate.wait()
            return seen

    source = Slow("s", state)
    h.sync.add(source)
    started = asyncio.ensure_future(h.sync.start())
    await timer.advance(0)
    # The watcher is already armed while the first load runs
    assert source.watching() == 1
    state["items"] = items(("a", "2", "a"))
    source.emit()
    source.emit()
    gate.set()
    await started
    assert loads["n"] == 1 and h.sync.definitions_of("s")[0].value == "1"
    await timer.advance(499)
    assert loads["n"] == 1
    await timer.advance(2)
    assert loads["n"] == 2 and h.sync.definitions_of("s")[0].value == "2"
    assert len(h.applied) == 2 and [d.key for d in h.applied[1]["diff"].changed] == ["a"]
    await timer.advance(5000)
    assert loads["n"] == 2
    h.sync.dispose()


async def test_a_reload_during_the_first_loads_waits_for_them_the_first_source_added_wins_the_name():
    timer = FakeTimer()
    h = Harness(debounce=10, timer=timer)
    gate = asyncio.Event()

    class Held(ListSource):
        async def load(self, ctx: Any) -> Any:
            await gate.wait()
            return self.state["items"]

    one = Held("one", {"items": items(("a", "1", "a.yaml"))})
    two = ListSource("two", {"items": items(("a", "2", "b.yaml"))}, fail_on_error=False)
    h.sync.add(one)
    h.sync.add(two)
    started = asyncio.ensure_future(h.sync.start())
    await timer.advance(0)
    two.emit()
    await timer.advance(50)
    await asyncio.sleep(0)
    gate.set()
    await started
    await timer.advance(50)
    await asyncio.sleep(0.01)
    assert [d.key for d in h.sync.definitions_of("one")] == ["a"]
    assert h.sync.definitions_of("two") == []
    assert any("is also defined by source one" in e["message"] for e in h.errors)
    h.sync.dispose()


async def test_a_failing_first_load_leaves_no_watcher_armed():
    h = Harness()
    source = ListSource("s", {"items": [], "fail": RuntimeError("boom")})
    h.sync.add(source)
    with pytest.raises(RuntimeError):
        await h.sync.start()
    assert source.watching() == 0


async def test_loads_of_one_source_never_overlap_signals_during_a_slow_load_run_after_it():
    h = Harness()
    gate = asyncio.Event()
    calls = {"n": 0}

    class Slow:
        id = "s"

        async def load(self, ctx: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                await gate.wait()
            return [Item("a", str(calls["n"]), "a")]

    h.sync.add(Slow())
    await h.sync.start()
    first = asyncio.ensure_future(h.sync.reload("s"))
    second = asyncio.ensure_future(h.sync.reload("s"))
    await asyncio.sleep(0.01)
    assert calls["n"] == 2
    gate.set()
    await asyncio.gather(first, second)
    assert calls["n"] == 3 and len(h.applied) == 3


async def test_works_with_file_items_end_to_end_temp_folder_add_edit_remove(tmp_path):
    put(tmp_path, "a.flow.yaml", "one")
    applied: list[Any] = []
    sync = DefinitionSourceSync("Flows", lambda c: [ResolvedDefinition(i.detail, sha(i.text), i.text, i.detail) for i in c["items"]], lambda c: applied.append(c["diff"]))
    sync.add(files_source(["*.flow.yaml"], EXT, base_dir=str(tmp_path), id="f"))
    await sync.start()
    put(tmp_path, "b.flow.yaml", "two")
    put(tmp_path, "a.flow.yaml", "uno")
    await sync.reload("f")
    os.remove(os.path.join(str(tmp_path), "a.flow.yaml"))
    await sync.reload("f")
    assert [[[x.key for x in d.added], [x.key for x in d.changed], [x.key for x in d.removed]] for d in applied] == [
        [["a.flow.yaml"], [], []], [["b.flow.yaml"], ["a.flow.yaml"], []], [[], [], ["a.flow.yaml"]]]
    sync.dispose()
