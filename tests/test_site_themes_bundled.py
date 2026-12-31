"""Themes, step 3 (Node: site-themes-bundled.test.ts): the themes that ship with the plugin.  Installed on start when missing or older, source ``bundled``,
never removed, replaced only by a newer upload.  The packed files come from ``plugins/site/scripts/pack_themes.py`` (git-ignored, in the published package);
the tests about the rules use packs made here."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterator

import pytest

from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.service import SYSTEM_CALLER, SiteService, SiteServiceOptions
from qodalis_server_site.themes import compare_versions

from .site_helpers import Api
from .site_themes_helpers import (BUNDLED_DIR, HAS_ENGINE_THEMES, HAS_PACKED_THEMES, SKIP_WITHOUT_ENGINE, SKIP_WITHOUT_PACKS, bundle_dir, pack_theme, remove_dir,
                                  start_themes, upload_to, with_version)

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


class Warnings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class Env:
    """Servers started over bundled folders; everything is cleaned up."""

    def __init__(self) -> None:
        self.dirs: list[str] = []
        self.harnesses: list[Any] = []
        self.warnings = Warnings()

    def folder(self, packs: dict[str, bytes]) -> str:
        d = bundle_dir(packs)
        self.dirs.append(d)
        return d

    def start(self, directory: Any, store: Any = None) -> Any:
        logger = logging.getLogger(f"site-themes-test-{len(self.harnesses)}")
        logger.addHandler(self.warnings)
        logger.setLevel(logging.WARNING)

        def configure(b: Any) -> None:
            b.set_logger(logger)
            if store is not None:
                b.use_store(store)

        h = start_themes("memory", directory, configure=configure)
        self.harnesses.append(h)
        return h


@pytest.fixture
def env() -> Iterator[Env]:
    e = Env()
    try:
        yield e
    finally:
        while e.harnesses:
            e.harnesses.pop().dispose()
        for d in e.dirs:
            remove_dir(d)


def test_are_present_on_first_start_without_an_upload_source_bundled_builtin_from_the_packed_files(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1")), "lumen-3.1.1.zip": pack_theme("lumen", with_version("3.1.1"))}))
    a = Api(h)
    listed = a.get("/themes").json()
    assert listed["total"] == 2
    assert [(t["id"], t["source"], t["builtin"], t["version"]) for t in listed["items"]] == [("harbor", "bundled", True, "3.1.1"), ("lumen", "bundled", True, "3.1.1")]
    assert a.get("/themes/lumen").json()["installedBy"] is None
    # the bundled install is not a person's action: nothing audited, no event
    assert [e for e in h.audit if str(e["event"]).startswith("site.theme.")] == []
    assert [e for e in h.events if str(e["type"]).startswith("site:theme-")] == []
    assert a.get("/themes/harbor/files/screenshots/cover.png").status_code == 200


def test_a_start_without_the_folder_or_with_a_bad_file_in_it_still_works_the_bad_file_is_left_out_and_logged(env):
    d = env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1")), "broken-1.0.0.zip": b"not a zip"})
    h = env.start(d)
    assert [t["id"] for t in Api(h).get("/themes").json()["items"]] == ["harbor"]
    assert any("broken-1.0.0.zip is not valid" in m for m in env.warnings.messages)
    assert Api(env.start("/no/such/folder")).get("/themes").json()["total"] == 0
    assert Api(env.start(False)).get("/themes").json()["total"] == 0


def test_cannot_be_removed_409_theme_builtin_only_a_newer_upload_replaces_one_and_an_older_one_cannot(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    a = Api(h)
    deleted = a.delete("/themes/harbor")
    assert (deleted.status_code, deleted.json()["code"]) == (409, "theme_builtin")
    older = upload_to(a, "/themes/upload?replace=1&downgrade=1", pack_theme("harbor", with_version("3.0.0")))
    assert (older.status_code, older.json()["code"]) == (409, "theme_builtin")
    newer = upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("3.2.0")))
    assert (newer.status_code, newer.json()["version"], newer.json()["source"], newer.json()["builtin"]) == (200, "3.2.0", "upload", False)
    assert len([e for e in h.audit if e["event"] == "site.theme.update"]) == 1


def test_an_upload_with_the_version_of_the_bundled_theme_is_refused_whatever_its_contents_only_a_higher_version_replaces_it(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    a = Api(h)
    other = upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", lambda files, m: (with_version("3.1.1")(files, m), files.append({"path": "css/extra.css", "content": b"/* more */"}))))
    assert (other.status_code, other.json()["code"]) == (409, "theme_builtin")
    shown = a.get("/themes/harbor").json()
    assert (shown["source"], shown["version"]) == ("bundled", "3.1.1")


def test_removing_the_upload_that_replaced_one_brings_the_bundled_copy_back(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    a = Api(h)
    upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("3.2.0")))
    assert a.delete("/themes/harbor").status_code == 204
    shown = a.get("/themes/harbor").json()
    assert (shown["version"], shown["source"], shown["builtin"]) == ("3.1.1", "bundled", True)
    # the reinstall is silent: one remove entry, no install of the bundled copy
    assert [e["event"] for e in h.audit if str(e["event"]).startswith("site.theme.")] == ["site.theme.update", "site.theme.remove"]


def test_the_next_start_installs_a_newer_bundled_copy_over_an_older_install_even_an_upload_and_leaves_an_equal_or_newer_one_alone(env):
    store = MemorySiteStore()
    first = env.start(env.folder({"harbor-3.0.0.zip": pack_theme("harbor", with_version("3.0.0")), "lumen-3.1.1.zip": pack_theme("lumen", with_version("3.1.1"))}), store)
    assert Api(first).get("/themes/harbor").json()["version"] == "3.0.0"
    upload_to(Api(first), "/themes/upload?replace=1", pack_theme("lumen", with_version("3.5.0")))
    env.harnesses.pop().dispose()
    second = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1")), "lumen-3.1.1.zip": pack_theme("lumen", with_version("3.1.1"))}), store)
    a = Api(second)
    harbor, lumen = a.get("/themes/harbor").json(), a.get("/themes/lumen").json()
    assert (harbor["version"], harbor["source"]) == ("3.1.1", "bundled")
    assert (lumen["version"], lumen["source"]) == ("3.5.0", "upload")


def test_a_theme_a_site_uses_is_replaced_by_the_newer_bundled_copy_the_site_keeps_its_theme_id(env):
    store = MemorySiteStore()
    first = env.start(env.folder({"harbor-3.0.0.zip": pack_theme("harbor", with_version("3.0.0"))}), store)
    site = Api(first).site()

    async def use() -> None:
        record = await store.get_site(site["id"])
        await store.save_site({**record, "themeId": "harbor", "themeVersion": "3.0.0", "revision": record["revision"] + 1}, create=False)

    first.client.portal.call(use)
    second = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}), store)
    shown = Api(second).get("/themes/harbor").json()
    assert (shown["version"], shown["usedBy"]) == ("3.1.1", 1)
    assert second.client.portal.call(store.get_site, site["id"])["themeId"] == "harbor"


class SlowStore(MemorySiteStore):
    """The first read of the theme ``harbor`` waits for a gate: the bundled install is still running while the test acts."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.first = True

    async def get_theme(self, theme_id: str):
        if self.first and theme_id == "harbor":
            self.first = False
            await self.gate.wait()
        return await super().get_theme(theme_id)


async def slow_service(directory: str) -> tuple[SiteService, SlowStore]:
    store = SlowStore()
    service = SiteService(SiteServiceOptions(store=store))
    service.themes.start_bundled(directory, store.ready, lambda m: None)
    await asyncio.sleep(0.05)  # the install is running and stands at the gate
    return service, store


async def test_removing_a_theme_while_the_bundled_install_is_still_running_waits_for_it_and_does_not_deadlock(env):
    service, store = await slow_service(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    removing = asyncio.ensure_future(service.themes.remove("harbor", SYSTEM_CALLER))
    await asyncio.sleep(0.15)
    assert not removing.done()
    store.gate.set()
    done, _ = await asyncio.wait({removing}, timeout=5)
    assert done, "deadlock: remove never finished"
    with pytest.raises(Exception) as err:
        removing.result()
    assert getattr(err.value, "status", None) == 409


async def test_taking_a_theme_lock_for_apply_waits_for_the_bundled_install_and_does_not_deadlock(env):
    service, store = await slow_service(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))

    async def locked() -> bool:
        async with service.theme_lock("harbor"):
            return (await store.get_theme("harbor")) is not None

    applying = asyncio.ensure_future(locked())
    await asyncio.sleep(0.15)
    assert not applying.done()
    store.gate.set()
    done, _ = await asyncio.wait({applying}, timeout=5)
    assert done, "deadlock: the lock was taken before the install finished"
    assert applying.result() is True


def test_the_ids_of_the_bundled_themes_are_taken_before_anything_can_register_a_pack_with_one_is_refused_at_once_and_removing_a_theme_leaves_its_id_reserved(env):
    from qodalis_server_site import QdSiteBuilder

    d = env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1")), "lumen-3.1.1.zip": pack_theme("lumen", with_version("3.1.1"))})
    plugin = QdSiteBuilder().background(False).set_console_dir(False).set_bundled_themes_dir(d).build()

    def pack(pack_id: str) -> dict:
        return {"id": pack_id, "name": pack_id, "blocks": [{"type": f"{pack_id}:grid", "name": "Grid", "category": "Shop", "template": "blocks/grid.html",
                                                         "fields": [{"name": "title", "label": "Title", "type": "string"}]}],
                "files": [{"path": "blocks/grid.html", "content": "<section>{{title}}</section>"}]}

    # nothing has been installed yet (there is no running loop), and the ids are taken
    taken = plugin.service.blocks.register(pack("harbor"))
    assert (taken["ok"], taken["errors"][0]["code"]) == (False, "pack_id_is_theme")
    assert 'theme with the id "harbor"' in taken["errors"][0]["message"]
    assert plugin.service.blocks.register(pack("shop"))["ok"] is True
    assert {"harbor", "lumen"} <= plugin.service.themes.known_ids
    assert plugin.service.themes._bundled_ids == {"harbor", "lumen"}


def test_removing_a_theme_that_replaced_a_bundled_one_leaves_the_bundled_id_reserved_for_the_packs(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    a = Api(h)
    upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("3.2.0")))
    assert a.delete("/themes/harbor").status_code == 204
    assert "harbor" in h.plugin.service.themes.known_ids
    refused = h.plugin.service.blocks.register({"id": "harbor", "name": "H", "blocks": [{"type": "harbor:grid", "name": "G", "category": "Shop", "template": "blocks/g.html", "fields": []}],
                                                "files": [{"path": "blocks/g.html", "content": "<p></p>"}]})
    assert refused["errors"][0]["code"] == "pack_id_is_theme"


def test_a_bundled_theme_that_cannot_be_installed_is_an_error_in_the_log_and_an_entry_in_the_health_list_site_not_silence(env):
    class Failing(MemorySiteStore):
        async def save_theme(self, theme: Any, files: Any, *, replace: bool = False) -> None:
            raise RuntimeError("disk full")

    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}), Failing())
    h.client.portal.call(h.plugin.themes_ready)
    h.client.portal.call(lambda: asyncio.sleep(0.1))
    assert any("installing the bundled theme harbor failed: disk full" in m for m in env.warnings.messages)
    entry = next(x for x in h.cli.builder.service_health.state() if x["id"] == "site")
    assert (entry["name"], entry["state"]) == ("Site builder", "failing")
    assert "disk full" in str(entry)


def test_a_bundled_theme_that_installs_leaves_site_ok_in_the_health_list(env):
    h = env.start(env.folder({"harbor-3.1.1.zip": pack_theme("harbor", with_version("3.1.1"))}))
    h.client.portal.call(h.plugin.themes_ready)
    h.client.portal.call(lambda: asyncio.sleep(0.1))
    entry = next(x for x in h.cli.builder.service_health.state() if x["id"] == "site")
    assert entry["state"] == "ok"


def test_compare_versions_decides_the_start_install():
    assert compare_versions("3.0.0", "3.1.1") < 0 and compare_versions("3.1.1", "3.1.1") == 0 and compare_versions("3.5.0", "3.1.1") > 0


@pytest.mark.skipif(not HAS_PACKED_THEMES, reason=SKIP_WITHOUT_PACKS)
def test_the_ten_packed_themes_of_the_package_all_install_on_a_first_start(env):
    h = env.start(str(BUNDLED_DIR))
    listed = Api(h).get("/themes?size=100").json()
    assert sorted(t["id"] for t in listed["items"]) == ["atlas", "ember", "folio", "harbor", "lumen", "manual", "market", "quill", "summit", "verde"]
    assert all(t["source"] == "bundled" and t["builtin"] and t["cover"] for t in listed["items"])
    assert env.warnings.messages == []
