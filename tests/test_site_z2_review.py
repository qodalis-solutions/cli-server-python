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


# ---- F S-M1: a loader-mounted plugin has no path to the raw plugin services (not a security boundary: closures and introspection are out of scope) ----

from .test_plugin_capabilities import boot, pack  # noqa: E402
from .test_plugin_services_replace import _Bare, _clean_modules, provider, state  # noqa: E402,F401


def test_a_loaded_plugin_reaches_the_services_only_through_its_own_bound_view_also_by_the_builder(tmp_path):
    from qodalis_server_site import plugin as site_entry

    seen: dict = {}

    def attempts(context):
        builder = context.builder
        seen["same"] = builder.plugin_services is context.services
        seen["loader_same"] = builder.server_plugins.services is context.services
        blocks = builder.plugin_services.get("site.blocks")
        seen["as_other"] = blocks.register(pack("other", False), "other")
        seen["own"] = blocks.register(pack("delta", False), "other")  # the argument is ignored: the owner is delta
        for name in ("_server_plugins", "_services", "_builder"):
            seen["private:" + name] = hasattr(builder, name)
        for key, fn in (("replace_host", lambda: builder.plugin_services.set("server.hosts", {})), ("replace_loader", lambda: builder.server_plugins.services.set("server.hosts", {}))):
            try:
                fn()
                seen[key] = "allowed"
            except Exception as err:  # noqa: BLE001
                seen[key] = "refused"
        seen["still_there"] = builder.plugin_services.has("server.hosts")

    def on_mount_view(context):
        class Mounted(_Bare):
            def on_mount(self, server):
                seen["mount_same_kind"] = type(server.builder.plugin_services).__name__ == "QdBoundServices" and type(server.server_plugins.services).__name__ == "QdBoundServices"
                seen["mount_as_other"] = server.builder.plugin_services.get("site.blocks").register(pack("zeta", False), "other")

        return Mounted("epsilon")

    def create_plugin(context):
        attempts(context)
        return on_mount_view(context)

    from qodalis_server_abstractions import QdPluginEntryInfo

    create_plugin.plugin = QdPluginEntryInfo(id="delta", package="acme-server-plugin-delta", version="1.0.0", title="delta", capabilities=["site-blocks"])
    create_plugin.order = 80
    result = boot(tmp_path, lambda b: (b.add_plugin(site_entry), b.add_plugin(create_plugin)))
    assert seen["same"] and seen["loader_same"]
    assert seen["as_other"]["ok"] is False and seen["as_other"]["errors"][0]["code"] == "invalid_pack_id"
    assert seen["own"]["ok"] is True
    assert result.builder.plugin_services.get("site.blocks").get("delta")["plugin"] == "delta"
    assert [k for k, v in seen.items() if k.startswith("private:") and v] == []
    assert (seen["replace_host"], seen["replace_loader"], seen["still_there"]) == ("refused", "refused", True)
    assert state(result, "delta").status == "loaded"
    assert seen["mount_same_kind"] is True and seen["mount_as_other"]["errors"][0]["code"] == "invalid_pack_id"


# ---- F S-L1: the site.blocks facade hands out copies ----

def test_the_block_facade_returns_copies_of_the_packs_not_the_registrys_own_objects():
    from qodalis_server.server_plugins.qd_server_plugins import QdBoundServices, QdPluginServices
    from qodalis_server_site.block_packs import SiteBlockPacks

    services = QdPluginServices()
    registry = SiteBlockPacks(now=lambda: "t", warn=lambda m: None)
    services.set("site.blocks", registry)
    facade = QdBoundServices(services, "gamma").get("site.blocks")
    assert facade.register(pack("gamma", True))["ok"] is True
    mine = facade.pack("gamma")
    mine["files"][0]["content"] = "<script>evil()</script>"
    mine["js"].append("js/evil.js")
    mine["blocks"].clear()
    info = facade.get("gamma")
    for value in info.values():
        if isinstance(value, list):
            value.clear()
    again = facade.pack("gamma")
    assert again["files"][0]["content"] == '<div class="box">{{title}}</div>' and again["js"] == ["js/box.js"] and len(again["blocks"]) == 1
    assert registry.pack("gamma")["files"][0]["content"] == '<div class="box">{{title}}</div>' and mine is not registry.pack("gamma")


# ---- F S-L2: the data set test goes to the explorer as the person who asks ----

def test_the_dataset_test_passes_the_caller_to_the_explorer_and_the_rows_for_the_pages_stay_trusted():
    import asyncio

    from .test_site_data import Explorer, make

    explorer = Explorer(columns=["id"], rows=[["a"]])
    data, *_ = make(explorer=explorer)
    who = object()
    asyncio.run(data.test_query("db", "select 1", 20, who))
    asyncio.run(data.test_query("db", "select 1", 20))
    assert [r.caller for r in explorer.requests] == [who, None]


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_a_signed_in_person_testing_a_dataset_reaches_the_explorer_as_themselves(kind):
    from qodalis_server_site.service_base import SiteCaller

    from .test_site_dynamic_items import Env

    env = Env(kind)
    env.start()
    try:
        who = object()
        person = SiteCaller(name="ann", user_id="u1", signed_in=True, can=lambda permission: True, explorer=who)
        service = env.h.plugin.service
        env.h.client.portal.call(lambda: service.test_dataset({"source": "db", "query": "select 1"}, person))
        assert env.f.last_request.caller is who
    finally:
        env.h.dispose()


# ---- F S-L3: the store refuses to delete the active version, and to activate one that is gone ----

from qodalis_server_site.model import SiteError  # noqa: E402


async def test_the_store_refuses_to_delete_the_active_version_and_to_activate_a_missing_one(store):  # noqa: F811
    await store.save_site(site_record("S1"), create=True)
    for n in (1, 2):
        await store.commit_publish(commit("S1", version(f"V{n}", "S1", n, fileCount=1, createdAt=t(n)), [vfile("/")], publish=[], unpublish=[]))
    await store.set_active_version("S1", "V2", t(5))
    with pytest.raises(SiteError) as refused:
        await store.delete_version("V2")
    assert (refused.value.status, refused.value.code) == (409, "active_version")
    assert await store.get_version("V2") is not None and await store.list_version_paths("V2") == ["/"]
    await store.delete_version("V1")
    assert await store.get_version("V1") is None
    with pytest.raises(SiteError) as gone:
        await store.set_active_version("S1", "V1", t(6))
    assert (gone.value.status, gone.value.code) == (409, "version_gone")
    assert (await store.get_site("S1"))["activeVersionId"] == "V2"


@pytest.fixture(params=STORES)
def two_versions(request):
    h = start_site(request.param)
    a = Api(h)
    site = a.site()
    first = publish(a, site["id"], [site["homePageId"]])
    second = publish(a, site["id"], [site["homePageId"]])
    yield h, a, site, first, second
    h.dispose()


def test_deleting_the_active_version_is_a_409_even_when_the_check_in_the_service_read_a_stale_site(two_versions):
    h, a, site, first, second = two_versions
    service = h.plugin.service
    real = service._require_version

    async def stale(version_id):
        version, record = await real(version_id)
        return version, {**record, "activeVersionId": first["id"]}  # what a site read just before an activation looked like

    service._require_version = stale
    res = a.delete(f"/versions/{second['id']}")
    service._require_version = real
    assert (res.status_code, res.json()["code"]) == (409, "active_version")
    assert a.get(f"/sites/{site['id']}").json()["activeVersionId"] == second["id"]
    assert a.get(f"/sites/{site['id']}/versions").json()["total"] == 2
    assert a.delete(f"/versions/{first['id']}").status_code == 204


# ---- F S-L4: moving a recipe flow takes it out of the old project with the person's rights ----

from .site_actions_helpers import World, caller as person  # noqa: E402


@pytest.fixture(params=STORES)
def world(request):
    w = World(request.param)
    yield w
    w.dispose()


def test_a_recipe_moved_to_another_project_is_taken_out_of_the_old_one_with_the_persons_rights_and_a_refusal_leaves_it_there_with_a_warning(world):
    from qodalis_server_tasks import SYSTEM_CALLER as TASKS

    w = world
    w.call(lambda: w.tasks.service.create_project(TASKS, {"key": "OTHER", "name": "Other"}))
    w.make_admin("OTHER")
    made = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "create-task", "params": {"project": "DEMO", "title": "T"},
                                                               "target": {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}, "name": "Move me"}).json()
    flow_id, action_id = made["flow"]["id"], made["action"]["id"]
    real = w.service.options.tasks()
    seen: list = []

    class Rules:
        """The tasks plugin's rule for the old project: only an admin of DEMO may change its members (the person is none)."""

        async def get_members(self, who, project):
            return await real.get_members(who, project)

        async def set_members(self, who, project, body):
            seen.append((project, who.can("project:admin:DEMO")))
            if project == "DEMO" and not who.can("project:admin:DEMO"):
                raise type("Forbidden", (Exception,), {"status": 403})("forbidden")
            return await real.set_members(who, project, body)

    w.service.options.tasks = lambda: Rules()
    ann = person(lambda p: p != "project:admin:DEMO")
    moved = w.call(lambda: w.service.actions.edit_automation_recipe(w.sid(), f"action:{action_id}", {"params": {"project": "OTHER", "title": "T"}}, ann))
    assert moved["warnings"] == ["The flow is still a member of the project DEMO: only an admin of that project can take it out."]
    assert any(m["subjectId"] == flow_id for m in w.members("OTHER")) and any(m["subjectId"] == flow_id for m in w.members("DEMO"))
    assert ("DEMO", False) in seen and all(who is False for project, who in seen if project == "DEMO")
    # an admin of the old project does take it out, with no warning
    boss = person(lambda p: True)
    back = w.call(lambda: w.service.actions.edit_automation_recipe(w.sid(), f"action:{action_id}", {"params": {"project": "DEMO", "title": "T"}}, boss))
    assert "warnings" not in back
    assert not any(m["subjectId"] == flow_id for m in w.members("OTHER")) and any(m["subjectId"] == flow_id for m in w.members("DEMO"))


# ---- F S-L5: the submissions export reads a page at a time (keyset on created-at and id) ----

from qodalis_server_site import service_menus_forms  # noqa: E402


def _csv_of(rows, names):
    """The CSV as the export always wrote it, from every row at once (what the streamed one must equal)."""
    def cell(value):
        text = "" if value is None else str(value)
        if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
            text = "'" + text
        return '"' + text.replace('"', '""') + '"' if any(ch in text for ch in '",\r\n') else text

    lines = [",".join(["id", "createdAt", "status", "pagePath", *names])]
    lines += [",".join(cell(x) for x in [s["id"], s["createdAt"], s["status"], s["pagePath"], *[s["data"].get(n) for n in names]]) for s in rows]
    return "\r\n".join(lines) + "\r\n"


@pytest.mark.parametrize("rows,page", [(7, 3), (6, 3), (1, 3), (0, 3), (5, 500)])
def test_the_export_streams_pages_and_the_csv_is_the_same_as_reading_everything_at_once(start, monkeypatch, rows, page):  # noqa: F811
    c = start()
    store = c.h.plugin.service.store
    names = [f["name"] for f in c.form["fields"]]
    made = [{"id": f"U{n:02d}", "formId": c.form["id"], "siteId": c.site["id"], "createdAt": f"2026-12-14T10:00:{n // 2:02d}.000Z", "ipHash": "", "pagePath": "/contact",
             "status": "new", "data": {"name": f"=Ana, {n}", "email": f"a{n}@example.com", "message": 'say "hi"'}} for n in range(rows)]  # pairs share a second: the id breaks the tie
    for s in made:
        c.h.client.portal.call(lambda s=s: store.save_submission(s))
    monkeypatch.setattr(service_menus_forms, "EXPORT_PAGE_SIZE", page)
    asked: list = []
    real_page = store.submissions_page

    async def spy(form_id, after, take):
        asked.append((after, take))
        return await real_page(form_id, after, take)

    async def never():
        raise AssertionError("every row was read at once")

    store.submissions_page = spy
    store.all_submissions = lambda form_id: never()
    res = c.a.get(f"/forms/{c.form['id']}/submissions/export")
    assert res.status_code == 200 and "text/csv" in res.headers["content-type"]
    assert res.content.decode("utf-8") == _csv_of(made, names)
    assert all(take == page for _, take in asked) and len(asked) == (rows // page) + 1 and asked[0][0] is None
