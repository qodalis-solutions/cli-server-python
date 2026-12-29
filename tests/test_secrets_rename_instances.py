"""Re-review finding 4: several copies of the server on one store.  A copy recovers a rename journal only when it is its own or nobody refreshed it for a
while; the copy that renames refreshes its journal between writes and gives up when the journal was taken from it.  Two services on one store, a stop at
each write of the rename.  Ported from cli-server-node ``src/__tests__/secrets-rename-instances.test.ts``."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any, Optional

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli_server_abstractions import secret_key

from .test_connections_core import Log, keys_of

#: Two minutes without a refresh: the copy that wrote the journal is gone.
RENAME_JOURNAL_STALE_MS = 120_000
CLOCK = {"t": 1_000_000}


class Shared:
    """The records every copy sees."""

    def __init__(self) -> None:
        self.records: dict[str, Any] = {}
        self.folders: dict[str, dict[str, Any]] = {}


class Connection:
    """One copy's connection to the shared records: it counts its writes and holds one of them until released, or dies after some."""

    shared = True
    folders_supported = True

    def __init__(self, data: Shared) -> None:
        self.data = data
        self.writes = 0
        self.hold_at: float = float("inf")
        self.die_after: float = float("inf")
        self._gate: Optional[asyncio.Event] = None
        self.reached = asyncio.Event()

    def arm(self, hold_at: float, die_after: float = float("inf")) -> None:
        self.writes, self.hold_at, self.die_after = 0, hold_at, die_after
        self.reached = asyncio.Event()
        self._gate = None

    def release(self) -> None:
        if self._gate is not None:
            self._gate.set()

    async def _write(self) -> None:
        self.writes += 1
        if self.writes > self.die_after:
            raise RuntimeError("process died")
        if self.writes == self.hold_at:
            self._gate = asyncio.Event()
            self.reached.set()
            await self._gate.wait()

    @staticmethod
    def _key(r: Any) -> str:
        return secret_key(r.name, r.environment)

    async def list(self):
        return [copy.deepcopy(r) for r in self.data.records.values()]

    async def get(self, k):
        r = self.data.records.get(k)
        return copy.deepcopy(r) if r is not None else None

    async def put(self, r, v=None):
        await self._write()
        self.data.records[self._key(r)] = copy.deepcopy(r)

    async def delete(self, k):
        await self._write()
        return self.data.records.pop(k, None) is not None

    async def list_folders(self):
        return [copy.deepcopy(f) for f in self.data.folders.values()]

    async def put_folder(self, f):
        await self._write()
        self.data.folders[f["path"]] = copy.deepcopy(f)

    async def delete_folder(self, p):
        await self._write()
        return self.data.folders.pop(p, None) is not None


def copy_of(instance_id: str, store: Any, tmp: str) -> CliSecrets:
    return CliSecrets(store=store, keys=keys_of(7, tmp), logger=Log(), instance_id=instance_id, now=lambda: CLOCK["t"], refresh_ms=3_600_000)


async def seeded(tmp: str):
    data = Shared()
    conn_a = Connection(data)
    a = copy_of("a", conn_a, tmp)
    await a.start()
    await a.set("old/a", "value-of-a-123456")
    await a.set("old/b", "value-of-b-123456")
    await a.put_folder("old", {"description": "the folder"})
    return data, conn_a, a


async def view(data: Shared, tmp: str) -> dict[str, Any]:
    """What a fresh copy sees on the store."""
    c = copy_of("check", Connection(data), tmp)
    await c.start()
    c.stop()
    names = sorted(i.name for i in (await c.list())["items"])
    return {
        "names": names, "folders": [f["path"] for f in c.folder_records() if not f["path"].startswith("$")],
        "value": c.get_sync(names[0]) if names else None, "journal": "$rename-journal" in data.folders,
    }


def names_json(names: list[str]) -> str:
    return json.dumps(names, separators=(",", ":"))


class TestTwoCopiesOnOneStore:
    async def test_rewrites_the_references_only_after_the_journal_says_the_new_names_are_complete(self, tmp_path):
        CLOCK["t"] = 1_000_000
        data, _conn, a = await seeded(str(tmp_path))
        phases: list[Any] = []

        async def rewriter(_renames):
            phases.append(json.loads(data.folders["$rename-journal"].get("description") or "{}").get("phase"))
            return {"updated": 0}

        a.add_rename_rewriter(rewriter)
        await a.rename_folder("old", "new")
        a.stop()
        assert phases == ["deleting"]

    async def test_another_copy_that_starts_or_refreshes_while_a_rename_is_in_progress_leaves_it_alone_at_every_write(self, tmp_path):
        for hold in range(1, 41):
            CLOCK["t"] = 1_000_000
            d = tmp_path / f"h{hold}"
            d.mkdir()
            data, conn_a, a = await seeded(str(d))
            conn_a.arm(hold)
            renaming = asyncio.ensure_future(_outcome(a.rename_folder("old", "new")))
            held = asyncio.ensure_future(conn_a.reached.wait())
            await asyncio.wait({renaming, held}, return_when=asyncio.FIRST_COMPLETED)
            is_held = held.done()
            if is_held:
                # the other copy starts and refreshes now, a few seconds into the rename
                CLOCK["t"] += 5_000
                b = copy_of("b", Connection(data), str(d))
                await b.start()
                await b.refresh()
                b.stop()
                conn_a.release()
            held.cancel()
            result = await renaming
            after = await view(data, str(d))
            label = f"held at write {hold}: {result}"
            a.stop()
            assert result == "done", label
            assert after["names"] == ["new/a", "new/b"], label
            assert after["folders"] == ["new"], label
            assert after["value"] == "value-of-a-123456", label
            assert after["journal"] is False, label
            if not is_held:
                break

    async def test_a_journal_nobody_refreshed_for_two_minutes_is_recovered_by_another_copy_the_folder_ends_under_one_name(self, tmp_path):
        for die in range(40):
            CLOCK["t"] = 1_000_000
            d = tmp_path / f"d{die}"
            d.mkdir()
            data, conn_a, a = await seeded(str(d))
            conn_a.arm(float("inf"), die)
            result = await _outcome(a.rename_folder("old", "new"))
            a.stop()
            if result == "done":
                break
            # a few seconds later: still its rename; after the stale time: recovered
            b = copy_of("b", Connection(data), str(d))
            CLOCK["t"] += 10_000
            await b.start()
            assert "$rename-journal" in data.folders or not data.folders.get("$rename-journal")  # (still there unless the cut was before it was written)
            CLOCK["t"] += RENAME_JOURNAL_STALE_MS + 1
            await b.refresh()
            # a rename that was completed for a dead copy gets its references rewritten by the rewriters registered next
            replayed: list[str] = []

            async def rewriter(renames, replayed=replayed):
                replayed.extend(renames.keys())
                return {"updated": 0}

            b.add_rename_rewriter(rewriter)
            await asyncio.sleep(0.01)
            b.stop()
            late = await view(data, str(d))
            label = f"died after {die} writes"
            assert (len(replayed) > 0) == (late["names"][0].startswith("new") and bool(data.records)), f"{label}: references of a completed rename are rewritten"
            assert late["journal"] is False, label
            assert names_json(late["names"]) in ('["new/a","new/b"]', '["old/a","old/b"]'), f"{label}: {late['names']}"
            assert late["folders"] == (["new"] if late["names"][0].startswith("new") else ["old"]), label
            assert late["value"] == "value-of-a-123456", label

    async def test_the_copy_that_renames_gives_up_when_its_journal_was_taken_over_while_it_was_held_and_loses_nothing(self, tmp_path):
        for hold in range(1, 41):
            CLOCK["t"] = 1_000_000
            d = tmp_path / f"t{hold}"
            d.mkdir()
            data, conn_a, a = await seeded(str(d))
            conn_a.arm(hold)
            renaming = asyncio.ensure_future(_outcome(a.rename_folder("old", "new")))
            held = asyncio.ensure_future(conn_a.reached.wait())
            await asyncio.wait({renaming, held}, return_when=asyncio.FIRST_COMPLETED)
            if not held.done():
                await renaming
                a.stop()
                break
            # held for longer than the stale time: the other copy takes the journal for a dead one's
            CLOCK["t"] += RENAME_JOURNAL_STALE_MS + 1
            b = copy_of("b", Connection(data), str(d))
            await b.start()
            b.stop()
            conn_a.release()
            held.cancel()
            result = await renaming
            a.stop()
            after = await view(data, str(d))
            label = f"held at write {hold}: {result}"
            assert names_json(after["names"]) in ('["new/a","new/b"]', '["old/a","old/b"]'), f"{label}: {after['names']}"
            assert after["folders"] == (["new"] if after["names"][0].startswith("new") else ["old"]), label
            assert after["value"] == "value-of-a-123456", label
            assert after["journal"] is False, label


async def _outcome(coro: Any) -> str:
    try:
        await coro
        return "done"
    except Exception as err:  # noqa: BLE001
        return f"cut: {err}"


class TestARenameAlwaysReleasesItsFlag:
    async def test_the_copy_that_renames_gives_up_without_touching_the_journal_or_the_keys_when_another_copy_took_the_journal_in_the_phase_deleting(self, tmp_path):
        CLOCK["t"] = 1_000_000
        data, _conn, a = await seeded(str(tmp_path))
        theirs: dict[str, str] = {}

        async def rewriter(renames):
            # another copy took the rename over (it completes it): its journal, in the phase deleting
            entry = data.folders["$rename-journal"]
            theirs["description"] = json.dumps({**json.loads(entry.get("description") or "{}"), "instance": "b", "phase": "deleting"})
            data.folders["$rename-journal"] = {**entry, "description": theirs["description"]}
            raise RuntimeError("the rewrite failed")

        a.add_rename_rewriter(rewriter)
        with pytest.raises(Exception):
            await a.rename_folder("old", "new")
        assert data.folders["$rename-journal"].get("description") == theirs["description"]
        assert sorted(data.records) == ["new/a", "new/b", "old/a", "old/b"]
        # this copy sees the old names again; the other copy's recovery decides what the store ends as
        assert sorted(i.name for i in (await a.list())["items"]) == ["old/a", "old/b"]
        a.stop()

    async def test_a_throw_that_is_not_an_error_of_a_write_still_releases_the_flag_so_a_stale_journal_is_recovered_later(self, tmp_path):
        CLOCK["t"] = 1_000_000
        _data, _conn, a = await seeded(str(tmp_path))

        async def rewriter(renames):
            return {"updated": 0}

        async def scanner(names):
            raise RuntimeError("scanner broke")

        a.add_rename_rewriter(rewriter)
        a.add_reference_scanner(scanner)

        def broken_emit(*args, **kwargs):
            raise RuntimeError("emit broke")

        a._emit = broken_emit  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="emit broke"):
            await a.rename_folder("old", "new")
        assert a._renaming is False
        a.stop()
