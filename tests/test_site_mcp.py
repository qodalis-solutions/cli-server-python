"""The site plugin's MCP tools: schemas, permissions and hints, reads, page create/update/conflict, publish on a server
that does not render, form submissions, permissions of the caller (ported from the Node ``site-commands-mcp.test.ts``)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server.mcp.core import is_read_only_tool
from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.mcp_tools import SiteMcpToolProvider
from qodalis_server_site.service import SiteService
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteServiceOptions

NAMES = ["site_sites_list", "site_pages_list", "site_page_get", "site_parts_list", "site_part_get", "site_blocks_catalog", "site_block_packs_list", "site_page_create", "site_page_update", "site_publish",
         "site_data_collections", "site_datasets_list", "site_form_submissions_list", "site_themes_list", "site_themes_store_list", "site_theme_apply", "site_scripts_list", "site_script_presets_list", "site_script_set", "site_maintenance_set", "site_actions_list", "site_automations_list"]
READS = ["site_sites_list", "site_pages_list", "site_page_get", "site_parts_list", "site_part_get", "site_blocks_catalog", "site_block_packs_list", "site_data_collections", "site_datasets_list", "site_form_submissions_list", "site_themes_list", "site_themes_store_list", "site_scripts_list", "site_script_presets_list", "site_actions_list", "site_automations_list"]
PERMISSIONS = {"site_sites_list": "site:read", "site_pages_list": "site:read", "site_page_get": "site:read", "site_parts_list": "site:read",
               "site_part_get": "site:read", "site_blocks_catalog": "site:read", "site_block_packs_list": "site:read",
               "site_page_create": "site:edit", "site_page_update": "site:edit", "site_publish": "site:publish", "site_data_collections": "site:read",
               "site_datasets_list": "site:admin", "site_form_submissions_list": "site:forms",
               "site_themes_list": "site:read", "site_themes_store_list": "site:themes", "site_theme_apply": "site:design", "site_scripts_list": "site:read", "site_script_presets_list": "site:read", "site_script_set": "site:scripts", "site_maintenance_set": "site:admin", "site_actions_list": "site:read", "site_automations_list": "site:read"}


def doc(*blocks: tuple[str, str]) -> dict[str, Any]:
    return {"version": 1, "blocks": [{"id": i, "type": "richText", "settings": {"body": body}} for i, body in blocks]}


class Rig:
    def __init__(self) -> None:
        self.audit: list[dict] = []

        async def audit(entry: dict) -> None:
            self.audit.append(entry)

        self.service = SiteService(SiteServiceOptions(store=MemorySiteStore(), audit=audit))
        self.tools = {t.name: t for t in SiteMcpToolProvider(self.service).get_tools(McpCallContext())}

    async def call(self, name: str, args: dict[str, Any] | None = None, permissions: list[str] | None = None):
        auth = None if permissions is None else SimpleNamespace(user_name="ann", user_id="u1", can=lambda p: p in permissions)
        return await self.tools[name].call(args or {}, McpCallContext(auth=auth))


@pytest.fixture
async def rig():
    r = Rig()
    await r.service.store.ready()
    r.site = await r.service.create_site({"name": "Demo"}, SYSTEM_CALLER)
    r.about = await r.service.create_page(r.site["id"], {"title": "About", "document": doc(("b1", "About us"))}, SYSTEM_CALLER)
    return r


def test_the_sixteen_tools_have_schemas_permissions_and_hints() -> None:
    tools = Rig().tools
    assert sorted(tools) == sorted(NAMES)
    for name, t in tools.items():
        assert t.input_schema["type"] == "object" and t.input_schema["additionalProperties"] is False
        assert t.required_permissions == [PERMISSIONS[name]]
        assert len(t.description) > 20
        assert is_read_only_tool(t) == (name in READS)
        # publishing and a script that runs in visitors' browsers are destructive (asked every time); the other changing tools carry no hint
        assert (t.annotations or None) == ({"readOnlyHint": True} if name in READS else {"destructiveHint": True} if name in ("site_publish", "site_script_set") else None)
    assert tools["site_pages_list"].input_schema["required"] == ["siteId"]
    assert tools["site_page_update"].input_schema["required"] == ["id", "revision"]
    assert tools["site_page_create"].input_schema["properties"]["layout"]["enum"] == ["default", "narrow", "landing"]
    assert tools["site_publish"].input_schema["properties"]["publish"]["items"] == {"type": "string"}


async def test_lists_sites_and_pages_reads_a_page_and_the_catalogue(rig: Rig) -> None:
    sites = await rig.call("site_sites_list", {"size": 5})
    assert not sites.is_error and sites.structured["total"] == 1 and sites.structured["items"][0]["id"] == rig.site["id"]
    assert (await rig.call("site_sites_list", {"page": 1, "size": 0})).is_error
    pages = await rig.call("site_pages_list", {"siteId": rig.site["id"], "q": "about"})
    assert [p["id"] for p in pages.structured["items"]] == [rig.about["id"]]
    assert "/about" in pages.text
    page = await rig.call("site_page_get", {"id": rig.about["id"]})
    assert page.structured["id"] == rig.about["id"] and page.structured["revision"] == 1 and page.structured["document"]["version"] == 1
    assert json.loads(page.text)["id"] == rig.about["id"]
    catalog = await rig.call("site_blocks_catalog")
    assert "hero" in [b["type"] for b in catalog.structured["blocks"]]
    assert (await rig.call("site_page_get", {"id": "nope"})).is_error
    assert (await rig.call("site_pages_list", {})).is_error


async def test_site_parts_list_filters_and_pages_site_part_get_answers_the_document_revision_and_usage(rig: Rig) -> None:
    header = await rig.service.create_part(rig.site["id"], {"kind": "header", "name": "Top"}, SYSTEM_CALLER)
    await rig.service.create_part(rig.site["id"], {"kind": "footer", "name": "Bottom"}, SYSTEM_CALLER)
    await rig.service.update_site(rig.site["id"], {"header": header["id"]}, SYSTEM_CALLER)
    listed = await rig.call("site_parts_list", {"siteId": rig.site["id"], "kind": "footer"})
    assert [p["name"] for p in listed.structured["items"]] == ["Bottom"]
    assert "footer" in listed.text and "Bottom (revision 1)" in listed.text
    assert (await rig.call("site_parts_list", {"siteId": rig.site["id"], "size": 1})).structured["total"] == 2
    one = await rig.call("site_part_get", {"id": header["id"]})
    assert one.structured["id"] == header["id"] and one.structured["revision"] == 1 and one.structured["usage"]["siteFields"] == ["header"]
    assert (await rig.call("site_part_get", {"id": "NOPE"})).is_error


async def test_empty_lists_say_so() -> None:
    r = Rig()
    assert (await r.call("site_sites_list")).text == "No sites"


async def test_creates_and_updates_a_page(rig: Rig) -> None:
    created = await rig.call("site_page_create", {"siteId": rig.site["id"], "title": "From MCP", "template": "landing"})
    assert not created.is_error
    page = created.structured
    assert page["title"] == "From MCP" and page["state"] == "draft" and page["revision"] == 1
    assert created.text == f"Created page {page['id']} ({page['path']})"
    updated = await rig.call("site_page_update", {"id": page["id"], "revision": 1, "title": "Renamed", "inSitemap": False})
    assert updated.structured["title"] == "Renamed" and updated.structured["revision"] == 2 and updated.structured["inSitemap"] is False
    stale = await rig.call("site_page_update", {"id": page["id"], "revision": 1, "title": "Late"})
    assert stale.is_error and "changed by someone else" in stale.text
    assert "site.page.create" in [e["event"] for e in rig.audit]


async def test_publish_is_an_error_where_the_server_does_not_render(rig: Rig) -> None:
    res = await rig.call("site_publish", {"siteId": rig.site["id"], "publish": [rig.site["homePageId"]], "note": "by mcp"})
    assert res.is_error and "does not render sites" in res.text
    assert (await rig.call("site_publish", {"siteId": "nope"})).is_error


async def test_lists_form_submissions_with_a_status_filter(rig: Rig) -> None:
    form = await rig.service.create_form(rig.site["id"], {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}, SYSTEM_CALLER)
    await rig.service.submit_form(form["id"], {"a": "via form"}, "10.0.0.1")
    res = await rig.call("site_form_submissions_list", {"formId": form["id"], "status": "new"})
    assert res.structured["total"] == 1 and res.structured["items"][0]["data"] == {"a": "via form"}
    assert "via form" in res.text
    assert (await rig.call("site_form_submissions_list", {"formId": form["id"], "status": "spam"})).structured["total"] == 0
    assert (await rig.call("site_form_submissions_list", {"formId": form["id"], "status": "spam"})).text == "No submissions"
    assert (await rig.call("site_form_submissions_list", {"formId": form["id"], "status": "bogus"})).is_error


async def test_a_caller_needs_the_permissions(rig: Rig) -> None:
    args = {"id": rig.about["id"], "revision": 1, "title": "x"}
    refused = await rig.call("site_page_update", args, ["site:read"])
    assert refused.is_error and "site:edit" in refused.text
    ok = await rig.call("site_page_update", args, ["site:read", "site:edit"])
    assert not ok.is_error
    assert (await rig.call("site_publish", {"siteId": rig.site["id"]}, ["site:edit"])).text.find("site:publish") >= 0
    form = await rig.service.create_form(rig.site["id"], {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}, SYSTEM_CALLER)
    assert (await rig.call("site_form_submissions_list", {"formId": form["id"]}, ["site:read"])).is_error
    assert not (await rig.call("site_form_submissions_list", {"formId": form["id"]}, ["site:forms"])).is_error


async def test_site_themes_list_pages_and_filters_and_site_theme_apply_puts_a_theme_and_undoes_it(rig: Rig) -> None:
    listed = await rig.call("site_themes_list", {"q": "nothing", "page": 1, "size": 5})
    assert not listed.is_error and listed.text == "No themes" and listed.structured["total"] == 0
    applied = await rig.call("site_theme_apply", {"siteId": rig.site["id"], "themeId": "base", "chrome": "keep"})
    assert not applied.is_error and applied.text == "Theme base is on the site (not published)"
    assert applied.structured["unpublished"] is True and "undo" in applied.structured
    undone = await rig.call("site_theme_apply", {"siteId": rig.site["id"], "restore": applied.structured["undo"]})
    assert not undone.is_error
    assert (await rig.call("site_theme_apply", {"siteId": rig.site["id"], "themeId": "nope"})).is_error
    assert (await rig.call("site_theme_apply", {"siteId": "NOPE", "themeId": "base"})).is_error
    refused = await rig.call("site_theme_apply", {"siteId": rig.site["id"], "themeId": "base"}, ["site:read", "site:edit"])
    assert refused.is_error and "site:design" in refused.text
    assert not (await rig.call("site_theme_apply", {"siteId": rig.site["id"], "themeId": "base"}, ["site:read", "site:design"])).is_error
    assert not (await rig.call("site_themes_list", {}, ["site:read"])).is_error


async def test_site_themes_store_list_lists_the_plugin_stores_themes_needs_site_themes_and_says_when_there_is_no_store(rig: Rig) -> None:
    from .site_theme_store_helpers import NAME, FakeStoreNet

    none = await rig.call("site_themes_store_list", {})
    assert none.is_error and "no Plugin store is configured" in none.text
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", versions=[{"version": "1.0.0", "raw": b""}, {"version": "1.1.0", "raw": b""}])
    rig.service.options.plugin_store = net.api
    listed = await rig.call("site_themes_store_list", {"q": "harbor", "page": 1, "size": 5})
    assert not listed.is_error and listed.structured["total"] == 1 and listed.structured["items"][0]["name"] == NAME and listed.structured["items"][0]["installed"] is None
    assert listed.text == f"{NAME} 1.1.0"
    assert (await rig.call("site_themes_store_list", {"q": "nothing"})).text == "No themes in the store"
    refused = await rig.call("site_themes_store_list", {}, ["site:read"])
    assert refused.is_error and "site:themes" in refused.text
    assert not (await rig.call("site_themes_store_list", {}, ["site:themes"])).is_error
    net.market_down = True
    down = await rig.call("site_themes_store_list", {})
    assert down.is_error and "cannot be reached" in down.text


async def test_site_maintenance_set_turns_one_site_on_with_a_retry_after_and_off(rig: Rig) -> None:
    on = await rig.call("site_maintenance_set", {"siteId": rig.site["id"], "on": True, "message": "Back soon", "retryAfter": 3600})
    assert not on.is_error and on.text == "The site is in maintenance"
    assert on.structured == {"siteId": rig.site["id"], "maintenance": True, "message": "Back soon", "retryAfter": 3600}
    assert (await rig.call("site_maintenance_set", {"siteId": rig.site["id"], "on": True, "retryAfter": 0})).is_error
    assert (await rig.call("site_maintenance_set", {"siteId": rig.site["id"], "on": True, "retryAfter": 86401})).is_error
    refused = await rig.call("site_maintenance_set", {"siteId": rig.site["id"], "on": False}, ["site:read", "site:design"])
    assert refused.is_error and "site:admin" in refused.text
    off = await rig.call("site_maintenance_set", {"siteId": rig.site["id"], "on": False})
    assert off.text == "The site is out of maintenance" and off.structured["retryAfter"] is None


async def test_site_script_presets_list_answers_the_presets_with_their_values(rig: Rig) -> None:
    r = await rig.call("site_script_presets_list", {}, ["site:read"])
    assert not r.is_error
    items = r.structured["items"]
    assert len(items) >= 5 and all("id" in x and "values" in x for x in items)


async def test_an_unknown_site_names_the_sites_the_caller_may_read_a_caller_without_site_read_learns_no_name(rig: Rig) -> None:
    import re
    other = await rig.service.create_site({"name": "Alpha", "pathPrefix": "/alpha"}, SYSTEM_CALLER)
    missing = await rig.call("site_pages_list", {"siteId": "my-site"})
    assert missing.is_error
    assert re.fullmatch(r"site not found: my-site; sites: Alpha \([0-9A-Z]{26}\), Demo \([0-9A-Z]{26}\)", missing.text)
    assert f"Demo ({rig.site['id']})" in missing.text and f"Alpha ({other['id']})" in missing.text
    assert (await rig.call("site_page_create", {"siteId": "nope", "title": "x"}, ["site:edit"])).text == "site not found: nope"
    assert re.match(r"site not found: nope; sites: Alpha .*Demo ", (await rig.call("site_pages_list", {"siteId": "nope"}, ["site:read"])).text)


async def test_the_list_of_sites_is_capped_at_ten(rig: Rig) -> None:
    import re
    for i in range(11):
        await rig.service.create_site({"name": f"S{i:02d}", "pathPrefix": f"/s{i}"}, SYSTEM_CALLER)
    text = (await rig.call("site_pages_list", {"siteId": "x"})).text
    assert text.endswith(", …")
    assert len(re.findall(r"\([0-9A-Z]{26}\)", text)) == 10


async def test_an_error_while_resolving_the_caller_is_an_error_result_not_an_exception(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from qodalis_server_site import mcp_tools

    def broken(_context: Any) -> Any:
        raise RuntimeError("no caller")

    monkeypatch.setattr(mcp_tools, "caller_of", broken)
    result = await rig.call("site_pages_list", {"siteId": rig.site["id"]})
    assert result.is_error and result.text == "no caller"
