"""Block packs: blocks that other plugins add to the site builder (``site.blocks``; Node: ``site-block-packs.test.ts``).  Registering, the checks, the list and files
routes, the catalogue, the built files and the page policy of every mix of scripts (the truth table of "Block packs rules"), a removed plugin, the client build, who may
register what, switching a pack off, and what the Console is told.  This server never renders: the build is made by the fake engine of ``packed_build`` below (the pack's
stylesheet and script under the names the engine gives them, on the pages that use one of its blocks), and a text change answers ``render_on_client`` (no text rebuild)."""

from __future__ import annotations

import base64
import html as html_lib
import re
from typing import Any, Iterator

import pytest

from qodalis_server_site.block_packs import MAX_BLOCK_PACKS, SiteBlockPacks, pack_hash
from qodalis_server_site.service_scripts import block_types_of

from .command_helpers import run_command
from .site_helpers import PNG, STORES, Api, Harness
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, digest, pack_theme, start_themes, upload_build, upload_to
from .test_site_scripts import with_scripts

needs_engine = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)
CODE = {"id": "hello", "name": "Hello", "enabled": True, "kind": "code", "code": "window.__hello = 1;", "placement": "bodyEnd", "pages": "all", "consent": "none"}
SANDBOX = "sandbox; default-src 'none'; style-src 'unsafe-inline'"


def shop(**over: Any) -> dict:
    pack: dict = {
        "id": "shop", "name": "Shop",
        "blocks": [{"type": "shop:grid", "name": "Grid", "category": "Shop", "template": "blocks/grid.html", "fields": [{"name": "title", "label": "Title", "type": "string"}]}],
        "css": ["css/shop.css"], "js": ["js/shop.js"],
        "files": [
            {"path": "blocks/grid.html", "content": '<section class="shop-grid"><h2>{{title}}</h2></section>'},
            {"path": "css/shop.css", "content": ".shop-grid{display:grid}"},
            {"path": "js/shop.js", "content": "window.__shop = 1;"},
        ],
        "publicRoutes": ["/api/qd/shop/public/"],
    }
    pack.update(over)
    return pack


def other(pack_id: str, **over: Any) -> dict:
    """A pack of another id (its block is ``<id>:grid``), without routes."""
    return shop(id=pack_id, blocks=[{"type": f"{pack_id}:grid", "name": "Grid", "category": "Shop", "template": "blocks/grid.html",
                                     "fields": [{"name": "title", "label": "Title", "type": "string"}]}], publicRoutes=None, **over)


def packed_build(bundle: dict) -> dict:
    """The fake engine with the packs of the bundle: for each page that uses a block of a pack, the block's template (the title filled in), the pack's stylesheet and
    its script linked on that page only, and the files under ``/assets/pack.<id>.<hash>.<ext>``; the theme's files as ``themed_build`` makes them."""
    built = with_scripts(bundle)
    files = list(built["files"])
    base = bundle["site"]["basePath"]
    pages = {p["path"]: p for p in bundle["pages"]}
    added: dict[str, dict] = {}
    for pack in bundle.get("packs", []):
        by_path = {f["path"]: f for f in pack["files"]}
        css = [(p, by_path[p]["content"]) for p in pack.get("css", [])]
        js = [(p, by_path[p]["content"]) for p in pack.get("js", [])]
        for path, page in pages.items():
            blocks = [b for b in _walk(page["document"]["blocks"]) if b["type"].startswith(pack["id"] + ":")]
            if not blocks:
                continue
            index = next(i for i, f in enumerate(files) if f["path"] == path and f["contentType"] == "text/html")
            text = files[index]["content"]
            head, body = "", ""
            for b in blocks:
                template = by_path[next(x["template"] for x in pack["blocks"] if x["type"] == b["type"])]["content"]
                body += template.replace("{{title}}", html_lib.escape(str(b.get("settings", {}).get("title", ""))))
            for _p, content in css:
                name = f"/assets/pack.{pack['id']}.{digest(content.encode())}.css"
                added[name] = {"path": name, "contentType": "text/css", "content": content}
                head += f'<link rel="stylesheet" href="{base}{name}">'
            for _p, content in js:
                name = f"/assets/pack.{pack['id']}.{digest(content.encode())}.js"
                added[name] = {"path": name, "contentType": "text/javascript", "content": content}
                body += f'<script src="{base}{name}" defer></script>'
            text = text.replace("</head>", head + "</head>", 1).replace("</body>", body + "</body>", 1)
            files[index] = {**files[index], "content": text}
    return {**built, "files": [*files, *added.values()]}


def _walk(blocks: list) -> Iterator[dict]:
    for b in blocks:
        yield b
        yield from _walk(b.get("children") or [])


def publish_packed(a: Api, site_id: str, pages: list, edit: Any = None) -> Any:
    made = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": []}).json()
    built = packed_build(made["bundle"])
    if edit:
        built = {**built, "files": edit(built["files"])}
    return upload_build(a, site_id, made, built, pages)


def ok_publish(a: Api, site_id: str, pages: list) -> dict:
    res = publish_packed(a, site_id, pages)
    assert res.status_code == 201, res.text
    return res.json()


def script_srcs(text: str) -> list[str]:
    return re.findall(r"<script\b[^>]*?\bsrc=\"([^\"]+)\"", text)


def csp(res: Any) -> str:
    return res.headers.get("content-security-policy", "")


class Warnings:
    """A logger that keeps the warnings."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def warning(self, message: str, *a: Any, **k: Any) -> None:
        self.lines.append(message % a if a else message)

    def info(self, *a: Any, **k: Any) -> None:
        pass

    def error(self, *a: Any, **k: Any) -> None:
        pass


class Rig:
    def __init__(self, h: Harness, a: Api, site: dict, page: dict) -> None:
        self.h, self.a, self.site, self.page = h, a, site, page
        self.blocks: SiteBlockPacks = h.plugin.service.blocks

    def get(self, path: str) -> Any:
        return self.h.client.get(path)

    def write(self, blocks: list) -> None:
        current = self.a.get(f"/pages/{self.page['id']}").json()
        res = self.a.put(f"/pages/{self.page['id']}", {"revision": current["revision"], "document": {"version": 1, "blocks": blocks}})
        assert res.status_code == 200, res.text


def rig_on(kind: str, **kw: Any) -> Rig:
    h = start_themes(kind, **kw)
    a = Api(h)
    site = a.site(pathPrefix="/p")
    page = a.page(site["id"], title="Shop", path="/shop")
    r = Rig(h, a, site, page)
    r.write([{"id": "g1", "type": "shop:grid", "settings": {"title": "Shelf"}}])
    return r


@pytest.fixture(params=STORES)
def rig(request: Any) -> Iterator[Rig]:
    r = rig_on(request.param)
    try:
        yield r
    finally:
        r.h.dispose()


@pytest.fixture
def memory() -> Iterator[Rig]:
    r = rig_on("memory")
    try:
        yield r
    finally:
        r.h.dispose()


# ---------------------------------------------------------------------------------------------------------------- registering


def test_a_good_pack_is_held_listed_paged_and_its_stylesheet_and_script_are_served_and_nothing_else(rig: Rig):
    a, blocks = rig.a, rig.blocks
    assert blocks.register(shop())["ok"] is True
    listed = a.get("/block-packs")
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert (item["id"], item["name"], item["scripts"], item["publicRoutes"], item["plugin"], item["disabled"]) == ("shop", "Shop", True, ["/api/qd/shop/public/"], "shop", False)
    assert item["blocks"] == [{"type": "shop:grid", "name": "Grid", "needsStorage": False}]
    assert a.get("/block-packs?size=1&page=2").json()["items"] == []
    assert a.get("/block-packs/shop").json()["id"] == "shop"
    css = a.get("/block-packs/shop/files/css/shop.css")
    assert (css.status_code, css.headers["content-type"], css.headers["x-content-type-options"]) == (200, "text/css; charset=utf-8", "nosniff")
    assert css.headers["content-security-policy"] == SANDBOX
    assert css.headers["cache-control"] == "private, no-cache"
    again = a.get("/block-packs/shop/files/css/shop.css", headers={"If-None-Match": css.headers["etag"]})
    assert again.status_code == 304
    assert a.get("/block-packs/shop/files/js/shop.js").status_code == 200
    assert a.get("/block-packs/shop/files/blocks/grid.html").status_code == 404
    assert a.get("/block-packs/nope").status_code == 404
    assert a.get("/block-packs/shop/files/css/none.css").status_code == 404
    assert a.get("/block-packs/shop/files/css/../blocks/grid.html").status_code == 404
    # the same id again replaces it; the pack is a copy of what the plugin gave
    mine = shop()
    blocks.register(mine)
    mine["name"] = "Changed afterwards"
    mine["files"][0]["content"] = "<p>changed</p>"
    assert a.get("/block-packs/shop").json()["name"] == "Shop"
    assert blocks.pack("shop")["files"][0]["content"].startswith("<section")
    assert blocks.unregister("shop") is True
    assert blocks.unregister("shop") is False
    assert a.get("/block-packs").json()["total"] == 0


def test_a_bad_pack_is_refused_with_its_errors_and_a_warning_in_the_log_and_never_raises():
    log = Warnings()
    r = rig_on("memory", configure=lambda b: b.set_logger(log))
    try:
        blocks = r.blocks
        bad = blocks.register(shop(files=[{"path": "blocks/grid.html", "content": "<script>x</script>"}, {"path": "css/shop.css", "content": '@import "x";'}, {"path": "js/shop.js", "content": ""}]))
        assert bad["ok"] is False
        assert {"forbidden_element", "css_import"} <= {e["code"] for e in bad["errors"]}
        assert any("block pack shop was refused" in w for w in log.lines)
        assert blocks.register(shop(id="Shop!"))["ok"] is False
        assert blocks.register(None)["ok"] is False
        assert blocks.register("shop")["ok"] is False
        assert blocks.register({})["ok"] is False
        for routes in (["/api/v1/qd/site/"], ["/anything"], ["/api/qd/shop?x=1"], ["/api/qd/../x"], ["/api/qd/shop/*"], [f"/api/qd/r{i}/" for i in range(11)], "/api/qd/shop/public/", [1]):
            assert blocks.register(shop(publicRoutes=routes))["ok"] is False, routes
        assert r.a.get("/block-packs").json()["total"] == 0
    finally:
        r.h.dispose()


def test_at_most_a_hundred_packs_and_a_pack_held_can_still_be_replaced(memory: Rig):
    blocks = memory.blocks
    for i in range(MAX_BLOCK_PACKS):
        assert blocks.register(other(f"pk{i:03d}"))["ok"] is True, i
    over = blocks.register(other("pk-over"))
    assert over["ok"] is False and over["errors"][0]["code"] == "too_many_packs"
    assert blocks.register(other("pk000"))["ok"] is True


# ---------------------------------------------------------------------------------------------------------------- the catalogue and the build


def test_the_catalogue_of_a_site_has_the_pack_blocks_under_the_pack_name_and_the_plain_one_does_not(rig: Rig):
    a, blocks = rig.a, rig.blocks
    assert not any(b["type"] == "shop:grid" for b in a.get(f"/catalog?site={rig.site['id']}").json()["blocks"])
    blocks.register(shop())
    catalog = a.get(f"/catalog?site={rig.site['id']}").json()
    assert next(b for b in catalog["blocks"] if b["type"] == "shop:grid")["pack"] == {"id": "shop", "name": "Shop"}
    assert "pack" not in next(b for b in catalog["blocks"] if b["type"] == "hero")
    assert not any(b["type"] == "shop:grid" for b in a.get("/catalog").json()["blocks"])


def test_a_page_that_uses_a_pack_block_links_its_stylesheet_and_script_only_there_and_the_policy_has_no_sandbox_the_exact_script_and_the_pack_routes(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    used = rig.get("/p/shop")
    assert 'class="shop-grid"' in used.text
    script = next(s for s in script_srcs(used.text) if re.search(r"/assets/pack\.shop\.[0-9a-f]{20}\.js$", s))
    assert re.search(r"/assets/pack\.shop\.[0-9a-f]{20}\.css", used.text)
    policy = csp(used)
    assert "sandbox" not in policy
    assert script in policy
    assert re.search(r"connect-src [^;]*/api/qd/site/public/ [^;]*/api/qd/shop/public/", policy)
    assert not re.search(r"connect-src[^;]*'self'", policy)
    served = rig.get(script)
    assert served.status_code == 200 and "javascript" in served.headers["content-type"] and "__shop" in served.text
    assert served.headers["content-security-policy"] == SANDBOX
    home = rig.get("/p")
    assert "pack.shop" not in home.text and "script-src" not in csp(home)


def test_a_version_records_the_packs_its_pages_use_with_their_hashes_and_not_the_ones_it_does_not(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    blocks.register(other("unused"))
    version = ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    stored = rig.h.client.portal.call(lambda: rig.h.plugin.service.store.get_version(version["id"]))
    assert stored["packs"] == [{"id": "shop", "hash": pack_hash(blocks.pack("shop"))}]
    assert stored["packBlocks"] == {"shop": ["shop:grid"]}
    # a version whose pages use no pack block records none
    rig.write([])
    plain = ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    assert "packs" not in rig.h.client.portal.call(lambda: rig.h.plugin.service.store.get_version(plain["id"]))


def test_the_bundle_carries_the_packs_as_base64_where_bytes_and_the_stamp_follows_them(memory: Rig):
    a, blocks = memory.a, memory.blocks
    binary = shop(files=[*shop()["files"], {"path": "assets/dot.png", "content": PNG}])
    assert blocks.register(binary)["ok"] is True
    body = a.post(f"/sites/{memory.site['id']}/bundle", {"publish": [memory.site["homePageId"]], "unpublish": []}).json()
    carried = next(p for p in body["bundle"]["packs"] if p["id"] == "shop")
    dot = next(f for f in carried["files"] if f["path"] == "assets/dot.png")
    assert dot == {"path": "assets/dot.png", "content": base64.b64encode(PNG).decode("ascii"), "encoding": "base64"}
    assert next(f for f in carried["files"] if f["path"] == "js/shop.js")["content"] == "window.__shop = 1;"
    blocks.register(shop())
    changed = a.post(f"/sites/{memory.site['id']}/bundle", {"publish": [memory.site["homePageId"]], "unpublish": []}).json()
    assert changed["stamp"] != body["stamp"]


def test_a_site_built_on_the_client_with_a_pack_publishes_its_script_is_one_the_server_knows_and_a_forged_one_is_refused(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    pages = [rig.site["homePageId"], rig.page["id"]]
    res = publish_packed(a, rig.site["id"], pages)
    assert res.status_code == 201, res.text
    assert any("pack.shop." in s for s in script_srcs(rig.get("/p/shop").text))
    forged = publish_packed(a, rig.site["id"], pages, lambda files: [*files, {"path": "/assets/pack.shop.0123456789abcdef0123.js", "contentType": "text/javascript", "content": "evil()"}])
    assert (forged.status_code, forged.json()["code"]) == (400, "script_unknown")
    swapped = publish_packed(a, rig.site["id"], pages, lambda files: [({**f, "content": "evil()"} if re.search(r"pack\.shop\.[0-9a-f]{20}\.js", f["path"]) else f) for f in files])
    assert (swapped.status_code, swapped.json()["code"]) == (400, "script_unknown")
    # a script of a pack that is not registered (or off) is not one the server knows either
    blocks.unregister("shop")
    gone = publish_packed(a, rig.site["id"], pages, lambda files: [*files, {"path": f"/assets/pack.shop.{digest(b'window.__shop = 1;')}.js", "contentType": "text/javascript", "content": "window.__shop = 1;"}])
    assert (gone.status_code, gone.json()["code"]) == (400, "script_unknown")


def test_a_pack_script_in_a_page_that_the_build_does_not_link_as_the_one_script_form_is_refused(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    pages = [rig.site["homePageId"], rig.page["id"]]
    res = publish_packed(a, rig.site["id"], pages, lambda files: [({**f, "content": f["content"].replace("</body>", "<script>alert(1)</script></body>")} if f["path"] == "/shop" else f) for f in files])
    assert res.status_code == 400 and res.json()["code"] == "invalid_build"


def test_a_text_change_answers_render_on_client_here_there_is_no_text_rebuild(memory: Rig):
    a = memory.a
    home = a.get(f"/pages/{memory.site['homePageId']}").json()
    a.put(f"/pages/{memory.site['homePageId']}", {"revision": home["revision"], "document": {"version": 1, "blocks": [{"id": "t1", "type": "richText", "settings": {"body": {"bind": {"text": "greeting"}}}}]}})
    memory.blocks.register(shop())
    ok_publish(a, memory.site["id"], [memory.site["homePageId"], memory.page["id"]])
    res = a.put(f"/sites/{memory.site['id']}/texts/greeting", {"value": "Hello"})
    assert res.status_code == 200
    assert res.json().get("rebuilt") in (None, False)


# ---------------------------------------------------------------------------------------------------------------- a removed plugin


def test_a_removed_plugin_its_script_stops_running_at_once_the_block_leaves_the_catalogue_and_a_publish_says_so(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    script = next(s for s in script_srcs(rig.get("/p/shop").text) if "pack.shop" in s)
    blocks.unregister("shop")
    # the stored page still links the script, but the policy no longer allows it
    assert script not in csp(rig.get("/p/shop"))
    assert not any(b["type"] == "shop:grid" for b in a.get(f"/catalog?site={rig.site['id']}").json()["blocks"])
    # the page still saves (the unknown block is only checked for structure) and publishes with a warning (the engine's block_unavailable: here the fake engine drops it)
    bundle = a.post(f"/sites/{rig.site['id']}/bundle", {"publish": [rig.page["id"]], "unpublish": []}).json()["bundle"]
    assert not bundle.get("packs")


# ---------------------------------------------------------------------------------------------------------------- the truth table


def test_row_engine_script_only_the_owner_has_none_and_no_pack_the_plain_policy(memory: Rig):
    ok_publish(memory.a, memory.site["id"], [memory.site["homePageId"]])
    policy = csp(memory.get("/p"))
    assert not re.search(r"script-src [^;]*/", policy) and "sandbox" not in policy


def test_row_owner_script_and_a_pack_no_sandbox_connect_src_self_the_owner_may_call_its_own_origin(memory: Rig):
    a = memory.a
    memory.blocks.register(shop())
    assert a.put(f"/sites/{memory.site['id']}", {"scripts": [CODE]}).status_code == 200
    ok_publish(a, memory.site["id"], [memory.site["homePageId"], memory.page["id"]])
    policy = csp(memory.get("/p/shop"))
    assert "sandbox" not in policy
    assert "connect-src 'self'" in policy
    assert "pack.shop" in policy and re.search(r"site\.[0-9a-f]{20}\.js", policy)


def with_theme(r: Rig, owner: bool = False) -> None:
    if owner:
        assert r.a.put(f"/sites/{r.site['id']}", {"scripts": [CODE]}).status_code == 200
    assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    r.blocks.register(shop())
    assert r.a.post(f"/sites/{r.site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    ok_publish(r.a, r.site["id"], [r.site["homePageId"], r.page["id"]])


@needs_engine
def test_row_a_pack_and_an_untrusted_uploaded_theme_script_sandboxed_both_scripts_allowed_connect_src_has_the_pack_routes(memory: Rig):
    with_theme(memory)
    policy = csp(memory.get("/p/shop"))
    assert "sandbox allow-scripts" in policy
    assert re.search(r"pack\.shop\.[0-9a-f]{20}\.js", policy) and re.search(r"theme\.[0-9a-f]{20}\.js", policy)
    assert re.search(r"connect-src [^;]*/api/qd/site/public/ [^;]*/api/qd/shop/public/", policy)


@needs_engine
def test_row_a_pack_an_owner_script_and_an_untrusted_theme_the_theme_script_is_left_out_no_sandbox(memory: Rig):
    with_theme(memory, owner=True)
    policy = csp(memory.get("/p/shop"))
    assert "sandbox" not in policy
    assert not re.search(r"theme\.[0-9a-f]{20}\.js", policy)
    assert "pack.shop" in policy


@needs_engine
def test_row_themescripts_deny_the_themes_script_is_left_out_the_pack_still_runs_it_is_plugin_code():
    r = rig_on("memory", configure=lambda b: b.theme_scripts("deny"))
    try:
        with_theme(r)
        policy = csp(r.get("/p/shop"))
        assert not re.search(r"theme\.[0-9a-f]{20}\.js", policy)
        assert "pack.shop" in policy and "sandbox" not in policy
    finally:
        r.h.dispose()


# ---------------------------------------------------------------------------------------------------------------- commands and MCP


def test_site_blocks_list_lists_the_packs_and_their_blocks_and_says_so_when_there_are_none(memory: Rig):
    h = memory.h
    assert "No block packs" in run_command(h.client, h.cli, "site blocks list").plain
    memory.blocks.register(shop())
    assert "shop:grid" in run_command(h.client, h.cli, "site blocks list").plain
    assert "publicRoutes" in run_command(h.client, h.cli, "site blocks list --json").plain
    assert "disable" in run_command(h.client, h.cli, "site blocks").plain


async def test_the_mcp_tools_site_block_packs_list_and_site_blocks_catalog_with_a_site_has_the_pack_blocks():
    from qodalis_server.mcp import McpCallContext
    from qodalis_server_site.memory_store import MemorySiteStore
    from qodalis_server_site.mcp_tools import SiteMcpToolProvider
    from qodalis_server_site.service import SiteService
    from qodalis_server_site.service_base import SYSTEM_CALLER, SiteServiceOptions

    service = SiteService(SiteServiceOptions(store=MemorySiteStore()))
    await service.store.ready()
    site = await service.create_site({"name": "Demo"}, SYSTEM_CALLER)
    service.blocks.register(shop())
    tools = {t.name: t for t in SiteMcpToolProvider(service).get_tools(McpCallContext())}
    packs = await tools["site_block_packs_list"].call({}, McpCallContext())
    assert not packs.is_error and packs.structured["total"] == 1 and packs.structured["items"][0]["id"] == "shop"
    assert "shop: shop:grid" in packs.text
    assert tools["site_block_packs_list"].required_permissions == ["site:read"]
    with_site = await tools["site_blocks_catalog"].call({"site": site["id"]}, McpCallContext())
    assert any(b["type"] == "shop:grid" for b in with_site.structured["blocks"])
    plain = await tools["site_blocks_catalog"].call({}, McpCallContext())
    assert not any(b["type"] == "shop:grid" for b in plain.structured["blocks"])
    assert (await tools["site_blocks_catalog"].call({"site": "nope"}, McpCallContext())).is_error


# ---------------------------------------------------------------------------------------------------------------- trust of a theme script (review 3 M-A4)


def set_source(r: Rig, source: str) -> None:
    store = r.h.plugin.store

    async def run() -> None:
        record = await store.get_theme("harbor")
        files = await store.read_theme_files("harbor")
        await store.save_theme({**record, "source": source}, [dict(f) for f in files], replace=True)

    r.h.client.portal.call(run)


@needs_engine
def test_a_version_built_with_an_uploaded_theme_stays_sandboxed_after_a_bundled_theme_with_that_id_replaces_it(memory: Rig):
    r = memory
    assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    assert r.a.post(f"/sites/{r.site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    pages = [r.site["homePageId"], r.page["id"]]
    ok_publish(r.a, r.site["id"], pages)
    assert "sandbox allow-scripts" in csp(r.get("/p/shop"))
    set_source(r, "bundled")
    # the installed theme is trusted now, the version was not built with a trusted one: still sandboxed
    assert "sandbox allow-scripts" in csp(r.get("/p/shop"))
    # a new publish is built with the trusted theme and is not sandboxed
    ok_publish(r.a, r.site["id"], pages)
    assert "sandbox" not in csp(r.get("/p/shop"))


@needs_engine
def test_a_version_built_with_a_trusted_theme_is_sandboxed_once_the_installed_theme_with_that_id_is_an_upload(memory: Rig):
    r = memory
    assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    set_source(r, "bundled")
    assert r.a.post(f"/sites/{r.site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    ok_publish(r.a, r.site["id"], [r.site["homePageId"], r.page["id"]])
    assert "sandbox" not in csp(r.get("/p/shop"))
    set_source(r, "upload")
    assert "sandbox allow-scripts" in csp(r.get("/p/shop"))


# ---------------------------------------------------------------------------------------------------------------- who may register what (review 3 Lows)


def test_public_routes_are_under_api_qd_plugin_public_only_the_pack_id_is_the_plugin_id_or_starts_with_it_another_plugin_never_replaces_a_pack(memory: Rig):
    blocks = memory.blocks
    for routes in (["/api/qd/fs/"], ["/api/qd/site/public/"], ["/api/qd/shop/other/"], ["/api/qd/shop/public/../x"], ["/api/qd/shop/public/*"],
                   [f"/api/qd/shop/public/r{i}" for i in range(9)], ["/api/qd/shop/public/a b"], ["/api/qd/shop/public/a?x=1"], ["/api/qd/shop/public/a/b/c/d/e/f/g/h"]):
        assert blocks.register(shop(publicRoutes=routes))["ok"] is False, routes
    assert blocks.register(shop(publicRoutes=["/api/qd/shop/public/", "/api/qd/shop/public/cart", "/api/qd/shop/public"]))["ok"] is True
    # the id: `shop` and `shop-extra` belong to the plugin `shop`; `other` is not shop's
    assert blocks.register(other("shop-extra"), "shop")["ok"] is True
    assert blocks.register(other("other"), "shop")["errors"][0]["code"] == "invalid_pack_id"
    # a pack held for `shop` cannot be taken by another plugin
    assert blocks.register(shop(), "shop-clone")["errors"][0]["code"] == "invalid_pack_id"
    taken = blocks.register(other("shop-extra"), "shop-ext")
    assert taken["ok"] is False and taken["errors"][0]["code"] == "invalid_pack_id"
    # the same id for another plugin whose name is a prefix of it: `shop-extra` is held for `shop`; plugin `shop-extra` itself has the id and is refused
    held = blocks.register(other("shop-extra"), "shop-extra")
    assert held["ok"] is False and held["errors"][0]["code"] == "pack_id_taken"
    assert blocks.register(shop(), "Shop")["errors"][0]["code"] == "invalid_plugin"
    assert blocks.register(shop(), "s")["errors"][0]["code"] == "invalid_plugin"
    assert blocks.unregister("shop-extra") is True


def test_a_pack_and_a_theme_never_share_an_id_in_either_order_409_pack_id_at_install(memory: Rig):
    r = memory
    r.blocks.register(other("lumen"))
    # a theme with a pack's id is refused at install
    if HAS_ENGINE_THEMES:
        clash = upload_to(r.a, "/themes/upload", pack_theme("lumen"), "l.zip")
        assert (clash.status_code, clash.json()["code"]) == (409, "pack_id")
        assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
        assert r.blocks.register(other("harbor"))["errors"][0]["code"] == "pack_id_is_theme"
        assert r.blocks.register(other("shop-two"), "shop")["ok"] is True
        # removing the theme frees the id
        assert r.a.delete("/themes/harbor").status_code == 204
        assert r.blocks.register(other("harbor"))["ok"] is True


def test_register_never_raises_a_function_or_a_getter_in_a_block_and_unknown_properties_are_not_kept(memory: Rig):
    blocks = memory.blocks
    bad = shop()
    bad["blocks"][0]["fields"] = [{"name": "title", "label": "Title", "type": "string", "fn": lambda: 1}]
    assert blocks.register(bad)["ok"] in (True, False)  # never raises; a value that is not JSON is refused
    assert blocks.pack("shop") is None or "fn" not in str(blocks.pack("shop"))

    class Boom(dict):
        def __getitem__(self, key: str) -> Any:
            if key == "template":
                raise RuntimeError("boom")
            return super().__getitem__(key)

        def get(self, key: str, default: Any = None) -> Any:
            if key == "template":
                raise RuntimeError("boom")
            return super().get(key, default)

    getter = shop()
    getter["blocks"][0] = Boom(getter["blocks"][0])
    assert blocks.register(getter)["ok"] is False
    cyclic = shop()
    cyclic["blocks"][0]["fields"][0]["loop"] = cyclic
    assert blocks.register(cyclic)["ok"] is False
    extra = shop()
    extra["blocks"][0]["secret"] = "x"
    extra["secret"] = "y"
    assert blocks.register(extra)["ok"] is True
    assert "secret" not in str(blocks.pack("shop"))
    assert list(blocks.pack("shop")) == ["id", "name", "blocks", "css", "js", "files", "publicRoutes"]


def test_a_replaced_pack_is_logged_when_its_files_changed_and_not_when_they_did_not():
    log = Warnings()
    r = rig_on("memory", configure=lambda b: b.set_logger(log))
    try:
        r.blocks.register(shop())
        r.blocks.register(shop())
        assert not any("replaced" in w for w in log.lines)
        r.blocks.register(shop(files=[*shop()["files"][:2], {"path": "js/shop.js", "content": "window.__shop = 2;"}]))
        assert any('"shop"' in w and "replaced" in w for w in log.lines)
    finally:
        r.h.dispose()


def test_the_capabilities_seam_defaults_to_allow_and_a_hook_may_refuse_a_pack_of_a_plugin_that_did_not_declare_them(memory: Rig):
    blocks = memory.blocks
    assert blocks.register(shop())["ok"] is True
    declared: dict[str, Any] = {"shop": ["site-blocks"], "pk": ["site-blocks", "visitor-scripts"]}
    guarded = SiteBlockPacks(now=lambda: "t", warn=lambda m: None, capabilities_of=lambda plugin: declared.get(plugin))
    refused = guarded.register(shop())
    assert refused["ok"] is False and refused["errors"][0]["code"] == "capability_missing"
    assert guarded.register(shop(js=None, files=[f for f in shop()["files"] if f["path"] != "js/shop.js"]))["ok"] is True
    assert guarded.register(other("pk"))["ok"] is True
    # a plugin the server did not load is not checked
    assert guarded.register(other("elsewhere"))["ok"] is True


# ---------------------------------------------------------------------------------------------------------------- switching a pack off


def test_switching_a_pack_off_its_blocks_leave_the_catalogue_its_script_is_not_allowed_and_on_again_brings_it_back(rig: Rig):
    a, blocks, h = rig.a, rig.blocks, rig.h
    blocks.register(shop())
    ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    script = next(s for s in script_srcs(rig.get("/p/shop").text) if "pack.shop." in s)
    item = a.get("/block-packs").json()["items"][0]
    assert (item["plugin"], item["disabled"], item["scripts"]) == ("shop", False, True)
    off = a.post("/block-packs/shop/disable")
    assert (off.status_code, off.json()["disabled"]) == (200, True)
    assert script not in csp(rig.get("/p/shop"))
    assert not any(b["type"] == "shop:grid" for b in a.get(f"/catalog?site={rig.site['id']}").json()["blocks"])
    assert a.get("/block-packs").json()["items"][0]["disabled"] is True
    bundle = a.post(f"/sites/{rig.site['id']}/bundle", {"publish": [rig.page["id"]], "unpublish": []}).json()["bundle"]
    assert not bundle.get("packs")
    assert a.post("/block-packs/shop/enable").json()["disabled"] is False
    assert script in csp(rig.get("/p/shop"))
    assert a.post("/block-packs/nope/disable").status_code == 404
    assert a.post("/block-packs/Bad!/disable").status_code == 404
    # the command, and the audit
    assert "switched off" in run_command(h.client, h.cli, "site blocks disable shop").plain
    assert blocks.is_disabled("shop") is True
    assert "off" in run_command(h.client, h.cli, "site blocks list").plain
    run_command(h.client, h.cli, "site blocks enable shop")
    assert blocks.is_disabled("shop") is False
    assert {"site.blockpack.disable", "site.blockpack.enable"} <= {e["event"] for e in h.audit}


def test_a_switch_is_kept_in_the_setting_when_there_is_one_and_the_pack_need_not_be_registered(memory: Rig):
    saved: list[list] = []
    state: list[str] = []

    async def save(ids: list) -> None:
        saved.append(ids)
        state[:] = ids

    blocks = SiteBlockPacks(now=lambda: "t", warn=lambda m: None, disabled=lambda: list(state), save_disabled=save)
    import asyncio

    asyncio.run(blocks.set_disabled("weather", True))
    asyncio.run(blocks.set_disabled("shop", True))
    asyncio.run(blocks.set_disabled("weather", False))
    assert saved == [["weather"], ["shop", "weather"], ["shop"]]
    assert blocks.is_disabled("shop") is True
    assert blocks.register(shop())["ok"] is True
    assert blocks.has("shop") is False and blocks.registered("shop") is True and blocks.pack("shop") is None and blocks.bundle_packs() == []


def test_the_page_policy_allows_only_the_script_the_registered_pack_has_now_a_replaced_packs_older_file_is_not_allowed(rig: Rig):
    a, blocks = rig.a, rig.blocks
    blocks.register(shop())
    ok_publish(a, rig.site["id"], [rig.site["homePageId"], rig.page["id"]])
    old = next(s for s in script_srcs(rig.get("/p/shop").text) if "pack.shop." in s)
    assert old in csp(rig.get("/p/shop"))
    blocks.register(shop(files=[*shop()["files"][:2], {"path": "js/shop.js", "content": "window.__shop = 99;"}]))
    assert old not in csp(rig.get("/p/shop"))


def test_a_block_pack_route_needs_site_admin_to_switch_a_pack_and_the_put_body_is_checked(memory: Rig):
    a, blocks = memory.a, memory.blocks
    blocks.register(shop())
    assert a.put("/block-packs/shop/disabled", {"disabled": True}).json()["disabled"] is True
    assert blocks.is_disabled("shop") is True
    assert a.put("/block-packs/shop/disabled", {"disabled": False}).json()["disabled"] is False
    assert a.put("/block-packs/shop/disabled", {}).status_code == 400
    assert a.put("/block-packs/shop/disabled", {"disabled": "yes"}).status_code == 400
    assert a.put("/block-packs/nope/disabled", {"disabled": True}).status_code == 404


# ---------------------------------------------------------------------------------------------------------------- what the Console is told (review 3 additions)


@needs_engine
def test_a_sandboxed_page_that_uses_a_pack_block_with_public_routes_a_publish_warning_and_pack_warnings_on_the_site(memory: Rig):
    r = memory
    assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    r.blocks.register(shop())
    assert r.a.post(f"/sites/{r.site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    version = ok_publish(r.a, r.site["id"], [r.site["homePageId"], r.page["id"]])
    assert any(w.startswith("pack_needs_origin: The block shop:grid (shop)") for w in version["warnings"])
    assert r.a.get(f"/sites/{r.site['id']}").json()["packWarnings"] == [{"code": "pack_needs_origin", "params": {"block": "shop:grid", "pack": "shop", "theme": "harbor"}}]
    assert r.a.get(f"/sites/{r.site['id']}/scripts").json()["packWarnings"] == r.a.get(f"/sites/{r.site['id']}").json()["packWarnings"]
    # a pack without public routes has nothing to reach
    r.blocks.register(shop(publicRoutes=None))
    assert r.a.get(f"/sites/{r.site['id']}").json()["packWarnings"] == []
    r.blocks.register(shop())
    # a trusted theme is not sandboxed
    set_source(r, "bundled")
    assert r.a.get(f"/sites/{r.site['id']}").json()["packWarnings"] == []


def test_a_site_without_a_pack_block_has_no_pack_warnings(memory: Rig):
    assert memory.a.get(f"/sites/{memory.site['id']}").json()["packWarnings"] == []
    assert memory.a.get(f"/sites/{memory.site['id']}/scripts").json()["packWarnings"] == []


def test_the_origin_check_is_true_only_for_a_site_served_on_its_own_host_name(memory: Rig):
    a = memory.a
    site = a.site(name="Own", pathPrefix="", hosts=["www.example.test"])
    ok_publish(a, site["id"], [site["homePageId"]])
    check = memory.blocks.origin_allowed
    assert memory.h.client.portal.call(check, "https://www.example.test") is True
    assert memory.h.client.portal.call(check, "https://WWW.example.test:8443") is True
    assert memory.h.client.portal.call(check, "https://evil.example") is False
    assert memory.h.client.portal.call(check, "null") is False
    assert memory.h.client.portal.call(check, "") is False


# ---------------------------------------------------------------------------------------------------------------- the final rules (Node 3d52c677, 16799e8b)


def test_block_types_of_reads_the_block_tree_a_text_that_contains_a_type_is_not_a_block_and_a_setting_named_type_is_not_one():
    text = '{"type":"shop:grid"} is how a block looks in JSON'

    def doc(blocks: list) -> dict:
        return {"document": {"version": 1, "blocks": blocks}}

    assert sorted(block_types_of([doc([{"id": "b1", "type": "richText", "settings": {"body": text}}])])) == ["richText"]
    deep = [doc([{"id": "b1", "type": "columns", "children": [{"id": "b2", "type": "columns", "children": [{"id": "b3", "type": "shop:grid", "settings": {}}]}]}])]
    assert sorted(block_types_of(deep)) == ["columns", "shop:grid"]
    # odd key order does not hide a block; a setting named type is not a block
    assert sorted(block_types_of({"pages": [{"document": {"blocks": [{"settings": {}, "id": "x", "type": "shop:grid"}]}}]})) == ["shop:grid"]
    assert sorted(block_types_of([{"blocks": [{"id": "a", "type": "hero", "settings": {"link": {"type": "shop:grid"}}}]}])) == ["hero"]


@needs_engine
def test_a_page_whose_text_merely_contains_the_type_of_a_pack_block_gives_no_pack_needs_origin_and_records_no_pack(memory: Rig):
    r = memory
    assert upload_to(r.a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    r.blocks.register(shop())
    assert r.a.post(f"/sites/{r.site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    r.write([{"id": "t1", "type": "richText", "settings": {"body": 'A block looks like {"type":"shop:grid"} in JSON'}}])
    version = ok_publish(r.a, r.site["id"], [r.site["homePageId"], r.page["id"]])
    assert not any(w.startswith("pack_needs_origin") for w in version["warnings"])
    assert r.a.get(f"/sites/{r.site['id']}").json()["packWarnings"] == []
    assert r.blocks.registered("shop")
    # a block of the pack deep in a tree is found
    r.write([{"id": "c1", "type": "columns", "settings": {}, "children": [{"id": "g1", "type": "shop:grid", "settings": {"title": "Shelf"}}]}])
    deeper = ok_publish(r.a, r.site["id"], [r.site["homePageId"], r.page["id"]])
    assert any(w.startswith("pack_needs_origin: The block shop:grid (shop)") for w in deeper["warnings"])


def test_the_bound_service_takes_the_owner_from_its_binding_never_from_an_argument_and_removes_only_its_own_packs(memory: Rig):
    blocks = memory.blocks
    alpha, beta = blocks.bound_to("alpha"), blocks.bound_to("beta")
    # another plugin's name as an argument or in the pack id never makes the owner
    assert alpha.register(other("beta-fake"), "beta")["errors"][0]["code"] == "invalid_pack_id"
    assert alpha.register(other("beta"), "alpha")["errors"][0]["code"] == "invalid_pack_id"
    assert alpha.register(other("alpha"), "beta")["ok"] is True
    assert alpha.register(other("alpha-more"))["ok"] is True
    assert beta.register(other("beta"))["ok"] is True
    assert blocks.get("alpha")["plugin"] == "alpha" and blocks.get("beta")["plugin"] == "beta"
    # the rest is the service's own
    assert alpha.has("beta") is True and alpha.registered("alpha-more") is True
    # a bound plugin removes only its own packs
    assert alpha.unregister("beta", "alpha") is False and blocks.has("beta") is True
    assert beta.unregister("beta") is True and blocks.has("beta") is False
    # the unbound service (host code) names the owner itself and may remove anything
    assert blocks.unregister("alpha-more") is True
    assert blocks.unregister("alpha", "beta") is False
