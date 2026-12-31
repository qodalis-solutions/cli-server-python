"""Follow-ups of the review of the Python site port (2026-12-30): T1 sorting by UTF-16 code units, T2 race tests of the remaining
reference-changing writes (each fails when the per-site lock is taken away: run with ``QD_TEST_NOLOCK=1`` to see it), T3 the root site
behind a proxy, T4 names and JavaScript whitespace (M2), T5 ``rebuildNeeded`` (L1), T6 the design permission of menus, T7 the revision
of a part."""

from __future__ import annotations

import asyncio
import contextlib
import os

import pytest
from starlette.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.services.qd_shell_session_manager import QdShellOptions
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_site import QdSiteBuilder
from qodalis_server_site.model import SiteError
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteCaller

from .site_helpers import ADMIN, STORES, Api, publish, publish_on_client, start_site


@pytest.fixture(params=STORES)
def env(request):
    h = start_site(request.param)
    a = Api(h)
    site = a.site()
    service = h.plugin.service
    if os.environ.get("QD_TEST_NOLOCK"):
        real = service.locked

        @contextlib.asynccontextmanager
        async def maybe(key):
            if key.startswith("pages:"):
                yield
            else:
                async with real(key):
                    yield

        service.locked = maybe
    try:
        yield a, h, site
    finally:
        h.dispose()


def part(a, site, **body):
    res = a.post(f"/sites/{site['id']}/parts", body)
    assert res.status_code == 201, res.text
    return res.json()


def run_in(h, fn):
    return h.client.portal.call(fn)


async def status_of(fn):
    try:
        return [200, await fn()]
    except SiteError as err:
        return [err.status, {"code": err.code, "field": err.field}]


def raced(h, target, method, first, second):
    """Runs ``first``; the first call of ``target.method`` is held back *before* it does its work (inside the lock when there is one);
    meanwhile ``second`` runs.  Returns ``(first result, second result)``."""
    original = getattr(target, method)

    async def go():
        reached = asyncio.Event()
        used = False

        async def held(*args, **kwargs):
            nonlocal used
            if not used:
                used = True
                reached.set()
                await asyncio.sleep(0.15)
            return await original(*args, **kwargs)

        setattr(target, method, held)
        try:
            one = asyncio.ensure_future(first())
            await reached.wait()
            setattr(target, method, original)
            two = await second()
            return await one, two
        finally:
            setattr(target, method, original)

    return run_in(h, go)


# ------------------------------------------------------------------------------------------------------------------------- T1

def test_t1_the_list_is_in_code_unit_order_so_an_astral_name_comes_before_a_high_bmp_one(env):
    a, _, site = env
    part(a, site, kind="snippet", name="\uff61")
    part(a, site, kind="snippet", name="😀")
    names = [p["name"] for p in a.get(f"/sites/{site['id']}/parts").json()["items"]]
    assert names == ["😀", "\uff61"]


# ------------------------------------------------------------------------------------------------------------------------- T2

def test_t2_update_part_takes_the_site_lock(env):
    a, h, site = env
    one = part(a, site, kind="snippet", name="One")
    s = h.plugin.service
    update, create = raced(h, s.store, "save_part",
                           lambda: status_of(lambda: s.update_part(one["id"], {"revision": 1, "name": "Taken"}, SYSTEM_CALLER)),
                           lambda: status_of(lambda: s.create_part(site["id"], {"kind": "snippet", "name": "Taken"}, SYSTEM_CALLER)))
    assert [update[0], create[0], create[1]["code"]] == [200, 409, "name_taken"]


def test_t2_duplicate_part_takes_the_site_lock(env):
    a, h, site = env
    one = part(a, site, kind="snippet", name="One")
    s = h.plugin.service
    first, second = raced(h, s.store, "save_part",
                          lambda: status_of(lambda: s.duplicate_part(one["id"], SYSTEM_CALLER)),
                          lambda: status_of(lambda: s.duplicate_part(one["id"], SYSTEM_CALLER)))
    assert [first[0], second[0]] == [200, 200]
    assert sorted([first[1]["name"], second[1]["name"]]) == ["One (copy 2)", "One (copy)"]


def test_t2_update_menu_and_delete_menu_take_the_site_lock(env):
    a, h, site = env
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    s = h.plugin.service
    delete, update = raced(h, s.store, "delete_menu",
                           lambda: status_of(lambda: s.delete_menu(menu["id"], SYSTEM_CALLER)),
                           lambda: status_of(lambda: s.update_menu(menu["id"], {"name": "Renamed"}, SYSTEM_CALLER)))
    assert [delete[0], update[0]] == [200, 404]
    assert a.get(f"/sites/{site['id']}/menus").json()["total"] == 0


def test_t2_move_page_takes_the_site_lock(env):
    a, h, site = env
    parent = a.page(site["id"], title="Parent", slug="parent")
    child = a.page(site["id"], title="Child", slug="child")
    s = h.plugin.service
    move, delete = raced(h, s.store, "move_pages",
                         lambda: status_of(lambda: s.move_page(child["id"], {"parentId": parent["id"]}, SYSTEM_CALLER)),
                         lambda: status_of(lambda: s.delete_page(parent["id"], SYSTEM_CALLER)))
    assert [move[0], delete[0], delete[1]["code"]] == [200, 409, "has_children"]


def test_t2_duplicate_page_takes_the_site_lock(env):
    a, h, site = env
    page = a.page(site["id"], title="P", slug="p")
    s = h.plugin.service
    first, second = raced(h, s.store, "save_page",
                          lambda: status_of(lambda: s.duplicate_page(page["id"], SYSTEM_CALLER)),
                          lambda: status_of(lambda: s.duplicate_page(page["id"], SYSTEM_CALLER)))
    assert [first[0], second[0]] == [200, 200]
    assert first[1]["slug"] != second[1]["slug"]


def test_t2_restore_takes_the_site_lock(env):
    a, h, site = env
    page = a.page(site["id"], title="P", slug="p")
    assert a.put(f"/pages/{page['id']}", {"revision": 1, "title": "P2"}).status_code == 200
    s = h.plugin.service
    restore, update = raced(h, s.store, "save_page",
                            lambda: status_of(lambda: s.restore_revision(page["id"], 1, SYSTEM_CALLER)),
                            lambda: status_of(lambda: s.update_page(page["id"], {"revision": 2, "title": "Other"}, SYSTEM_CALLER)))
    assert [restore[0], update[0], update[1]["code"]] == [200, 409, "conflict"]


# ------------------------------------------------------------------------------------------------------------------------- T3

def _root_site(trust_proxy: bool, hosts: list[str]):
    server = QdServerOptions(allowed_hosts=["www.example.com", "other.example.com"], shell=QdShellOptions(trust_proxy=trust_proxy))
    cli = create_qd_server(server)
    admin = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("t3").set_redirect_root(True).build(
        AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder))
    site_plugin = QdSiteBuilder().background(False).set_console_dir(False).use_services(cli.builder.plugin_services).build()
    cli.mount_plugin(admin)
    cli.mount_plugin(site_plugin)
    client = TestClient(cli.app)
    client.__enter__()
    site = client.post(f"{ADMIN}/sites", json={"name": "Root", "pathPrefix": "", "hosts": hosts}).json()
    assert publish_on_client(Api(type("H", (), {"client": client})()), site["id"], [site["homePageId"]]).status_code == 201  # type: ignore[arg-type]
    return client, admin


def test_t3_a_root_site_that_lists_hosts_wins_behind_a_trusted_proxy_by_the_forwarded_host():
    client, admin = _root_site(True, ["www.example.com"])
    try:
        # The proxy talks to the server as ``localhost`` and tells the host it was asked for
        res = client.get("/", headers={"host": "localhost", "x-forwarded-host": "www.example.com"}, follow_redirects=False)
        assert res.status_code == 200
        # Another host: no site answers, so the Console redirect works as before
        other = client.get("/", headers={"host": "localhost", "x-forwarded-host": "other.example.com"}, follow_redirects=False)
        assert other.status_code == 302
    finally:
        client.__exit__(None, None, None)
        admin.log_buffer.uninstall_handler()


def test_t3_a_root_site_that_lists_hosts_does_not_win_for_another_host_without_a_proxy():
    client, admin = _root_site(False, ["www.example.com"])
    try:
        res = client.get("/", headers={"x-forwarded-host": "www.example.com"}, follow_redirects=False)
        assert res.status_code == 302  # the forwarded header is not trusted
    finally:
        client.__exit__(None, None, None)
        admin.log_buffer.uninstall_handler()


# ------------------------------------------------------------------------------------------------------------------------- T4 (M2)

def test_t4_names_are_trimmed_with_the_javascript_whitespace_set(env):
    a, _, site = env
    created = part(a, site, kind="header", name="Header")
    # U+FEFF is trimmed by JavaScript (not by str.strip): the same name
    dup = a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "\ufeffHeader\u2003"})
    assert [dup.status_code, dup.json()["code"]] == [409, "name_taken"]
    # U+001F and U+0085 are not trimmed by JavaScript (str.strip would): another name, stored as sent
    other = a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "Header\u001f"})
    assert other.status_code == 201 and other.json()["name"] == "Header\u001f"
    nel = a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "\u0085Header"})
    assert nel.status_code == 201 and nel.json()["name"] == "\u0085Header"
    assert created["name"] == "Header"
    found = a.get(f"/sites/{site['id']}/parts", params={"q": "\ufeffheader "}).json()
    assert {p["name"] for p in found["items"]} == {"Header", "Header\u001f", "\u0085Header"}


# ------------------------------------------------------------------------------------------------------------------------- T5 (L1)

def test_t5_rebuild_needed_comes_from_the_request_that_moves_the_site(env):
    a, h, site = env
    publish(a, site["id"], [site["homePageId"]])
    s = h.plugin.service
    # A request that changes nothing is answered as it is
    same = a.put(f"/sites/{site['id']}", {"name": site["name"]}).json()
    assert "rebuilt" not in same and same["rebuildNeeded"] is False
    # A name-only request that waits for a move of the prefix is not a rebuild
    move, rename = raced(h, s.store, "save_site",
                         lambda: status_of(lambda: s.update_site(site["id"], {"pathPrefix": "/moved"}, SYSTEM_CALLER)),
                         lambda: status_of(lambda: s.update_site(site["id"], {"name": "Renamed"}, SYSTEM_CALLER)))
    assert move[0] == 200 and rename[0] == 200
    assert move[1].get("rebuildNeeded") is True
    # a rename feeds the pages as well: the flag is the site's state (the live version is older than the site), not the request's
    assert rename[1]["rebuilt"] is False and rename[1]["rebuildNeeded"] is True


# ------------------------------------------------------------------------------------------------------------------------- T6

def test_t6_a_menu_that_is_the_sites_header_menu_or_in_a_footer_part_needs_design(env):
    a, h, site = env
    s = h.plugin.service
    editor = SiteCaller(name="ed", user_id="u1", signed_in=True, can=lambda permission: permission in ("site:read", "site:edit"))
    header_menu = a.post(f"/sites/{site['id']}/menus", {"name": "H", "items": []}).json()
    assert a.put(f"/sites/{site['id']}", {"headerMenuId": header_menu["id"]}).status_code == 200
    footer_menu = a.post(f"/sites/{site['id']}/menus", {"name": "F", "items": []}).json()
    inactive = part(a, site, kind="footer", name="Inactive", document={"version": 1, "blocks": [
        {"id": "m1", "type": "menu", "settings": {"menu": footer_menu["id"]}}]})
    assert inactive["kind"] == "footer"  # a footer part the site does not use

    async def attempt(menu_id):
        return await status_of(lambda: s.update_menu(menu_id, {"name": "Changed"}, editor))

    assert run_in(h, lambda: attempt(header_menu["id"]))[0] == 403
    assert run_in(h, lambda: attempt(footer_menu["id"]))[0] == 403
    plain = a.post(f"/sites/{site['id']}/menus", {"name": "Plain", "items": []}).json()
    assert run_in(h, lambda: attempt(plain["id"]))[0] == 200


# ------------------------------------------------------------------------------------------------------------------------- T7

@pytest.mark.parametrize("revision", ["x", 1.5, None])
def test_t7_a_part_update_needs_an_integer_revision(env, revision):
    a, _, site = env
    one = part(a, site, kind="snippet", name="One")
    body = {"name": "Two"} if revision is None else {"name": "Two", "revision": revision}
    res = a.put(f"/parts/{one['id']}", body)
    assert res.status_code == 400
    if revision is None:
        assert (res.json()["code"], res.json()["field"]) == ("revision_required", "revision")
    else:
        assert (res.json()["code"], res.json()["field"]) == ("invalid", "revision")
