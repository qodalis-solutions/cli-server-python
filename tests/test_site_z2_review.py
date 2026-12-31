"""Items of the final Python review (the second pass included): the per-form submission option, the version meta, the sandboxed theme scripts, the site search, the MCP script
revision, the block pack facade, the data explorer caller, deleting versions, moving recipe flows and the paged submissions export."""

from __future__ import annotations

import pytest

from .test_site_forms import VALID, start  # noqa: F401  (fixture)


def test_a_form_takes_the_per_form_option_not_the_built_in_total(start):  # noqa: F811
    c = start()
    assert c.h.plugin.service.options.submissions_per_form_per_hour is None
    c.h.plugin.service.options.submissions_per_form_per_hour = 2
    assert [c.post(VALID, accept="application/json").status_code for _ in range(3)] == [201, 201, 429]


# ---- B: reading a site never reads the content of the files of its live version ----

from .site_helpers import STORES, Api, publish, start_site  # noqa: E402
from .test_site_store import commit, site as site_record, store, t, version, vfile  # noqa: E402,F401  (fixture)


async def test_the_store_lists_the_paths_of_a_version_without_their_content(store):  # noqa: F811
    await store.save_site(site_record("S1"), create=True)
    v = version("V1", "S1", 1, fileCount=3, createdAt=t(20))
    await store.commit_publish(commit("S1", v, [vfile("/b"), vfile("/", "<h1>é</h1>"), vfile("/a")], publish=[], unpublish=[]))
    assert await store.list_version_paths("V1") == ["/", "/a", "/b"]
    assert await store.list_version_paths("none") == []


@pytest.fixture(params=STORES)
def published(request):
    h = start_site(request.param)
    a = Api(h)
    site = a.site()
    publish(a, site["id"], [site["homePageId"]])
    spy = []
    store = h.plugin.service.store
    real = store.list_version_files

    async def spied(version_id):
        spy.append(version_id)
        return await real(version_id)

    store.list_version_files = spied
    yield h, a, site, spy
    h.dispose()


def test_a_new_version_records_no_scripts_and_reading_the_site_reads_no_file_content(published):
    h, a, site, spy = published
    service = h.plugin.service
    active = a.get(f"/sites/{site['id']}").json()
    assert a.get("/sites").json()["total"] >= 1
    version = h.client.portal.call(lambda: service.store.get_version(active["activeVersionId"]))
    assert version["scriptIds"] == []
    assert h.client.portal.call(lambda: service.live_runs_unsandboxed_script(active)) is False
    assert spy == []


def test_a_version_from_before_identities_is_judged_by_the_paths_of_its_files_only(published):
    h, a, site, spy = published
    service = h.plugin.service
    store = service.store
    get_version = store.get_version
    paths: list = []

    async def old_version(version_id):
        found = await get_version(version_id)
        return {k: v for k, v in found.items() if k != "scriptIds"} if found else found

    async def only_paths(version_id):
        paths.append(version_id)
        return ["/", "/assets/site.0123456789abcdef0123.js"]

    store.get_version = old_version
    store.list_version_paths = only_paths
    active = a.get(f"/sites/{site['id']}").json()
    paths.clear()
    assert h.client.portal.call(lambda: service.live_runs_unsandboxed_script(active)) is True
    assert paths == [active["activeVersionId"]] and spy == []


# ---- C: the only scripts on the live pages are those of a sandboxed theme (and a pack): nothing runs on the server's own origin ----

from types import SimpleNamespace  # noqa: E402

from qodalis_server_site.service_scripts import SiteScriptsMixin  # noqa: E402


def _live_runs(version, theme):
    async def get_version(_id):
        return version

    async def get_theme(_id):
        return theme

    me = SimpleNamespace(store=SimpleNamespace(get_version=get_version, get_theme=get_theme), themes=SimpleNamespace(scripts_active=lambda t: bool(t.get("hasScripts"))),
                         blocks=SimpleNamespace(pack=lambda _id: {"id": _id, "js": "x()"}))
    return asyncio_run(SiteScriptsMixin.live_runs_unsandboxed_script(me, {"activeVersionId": "V"}))


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def test_a_sandboxed_theme_script_takes_the_page_and_its_packs_into_the_sandbox():
    version = {"id": "V", "scriptIds": [], "themeId": "t", "themeScripts": ["h"], "themeTrusted": False, "packs": [{"id": "shop", "hash": "h"}]}
    assert _live_runs(version, {"id": "t", "hasScripts": True, "source": "uploaded"}) is False
    # a trusted theme's script runs on the server's origin; no theme script: the pack's does
    trusted = {**version, "themeTrusted": True}
    assert _live_runs(trusted, {"id": "t", "hasScripts": True, "source": "bundled"}) is True
    assert _live_runs({**version, "themeScripts": None}, {"id": "t", "hasScripts": True, "source": "uploaded"}) is True


# ---- E (S3): MCP site_script_set sends the revision it read ----

import asyncio  # noqa: E402

from qodalis_server.mcp import McpCallContext  # noqa: E402
from qodalis_server_site.mcp_tools import SiteMcpToolProvider  # noqa: E402
from qodalis_server_site.memory_store import MemorySiteStore  # noqa: E402
from qodalis_server_site.service import SiteService  # noqa: E402
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteServiceOptions  # noqa: E402

_SCRIPT = {"id": "hello", "name": "Hello", "enabled": True, "kind": "code", "code": "window.__hello = 1;", "placement": "bodyEnd", "pages": "all", "consent": "none"}


def test_mcp_script_set_is_a_conflict_when_the_site_changed_after_it_was_read():
    service = SiteService(SiteServiceOptions(store=MemorySiteStore()))
    tool = {t.name: t for t in SiteMcpToolProvider(service).get_tools(McpCallContext())}["site_script_set"]

    async def go() -> None:
        await service.store.ready()
        site = await service.create_site({"name": "Demo"}, SYSTEM_CALLER)
        real = service.require_site
        reads = []

        async def changing(site_id):
            found = await real(site_id)
            reads.append(site_id)
            if len(reads) == 2:  # the first read is the permission check; right after the second (the one the tool saves from) someone else saves the site
                await service.update_site(site_id, {"description": "changed"}, SYSTEM_CALLER)
            return found

        service.require_site = changing
        refused = await tool.call({"siteId": site["id"], "script": _SCRIPT}, McpCallContext())
        assert refused.is_error and "changed by someone else" in refused.text
        assert (await real(site["id"])).get("scripts") in (None, [])
        service.require_site = real
        saved = await tool.call({"siteId": site["id"], "script": _SCRIPT}, McpCallContext())
        assert not saved.is_error and len(saved.structured["scripts"]) == 1

    asyncio.run(go())
