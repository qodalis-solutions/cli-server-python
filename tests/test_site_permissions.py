"""The site plugin on a protected server (Node: site-permissions.test.ts): the permission catalog; every admin route against every role (the
route gate is site:read, the service checks the permission of each action); per-field checks of PUT /sites/{id}; public routes and served pages
need no sign-in.  Publishing goes the client path (bundle, the fake engine, versions): this server never renders."""

from __future__ import annotations

from typing import Any, Iterator

import pytest

from .command_helpers import run_command, sub_permissions
from .site_helpers import ADMIN, PUBLIC, form_block, start_site
from .site_helpers_auth import ROLES, Protected, publish_as, seed, start_protected

_counter = 0


@pytest.fixture
def prot() -> Iterator[tuple[Protected, dict[str, Any]]]:
    p = start_protected()
    try:
        data = seed(p)
        # One published version, as the client path makes it
        res = publish_as(p, p.tokens["everything"], data["site"]["id"], [data["site"]["homePageId"]])
        assert res.status_code == 201, res.text
        data["version"] = res.json()
        yield p, data
    finally:
        p.dispose()


def different(current: dict, key: str, extra: dict) -> Any:
    """A value for the site field that differs from the current one (a change that leaves the value as it is needs no permission)."""
    global _counter
    _counter += 1
    if key == "indexable":
        return not current[key]
    if key == "hosts":
        return [f"h{_counter}.example.com"]
    if key == "baseUrl":
        return f"https://x{_counter}.example.com/demo"
    if key == "pathPrefix":
        return f"/p{_counter}"
    if key == "theme":
        return {**current["theme"], "radius": (current["theme"]["radius"] % 20) + 4 + (_counter % 3)}
    if key in ("logoMediaId", "faviconMediaId"):
        return None if current.get(key) else extra["mediaId"]
    if key in ("headerMenuId", "footerMenuId"):
        return None if current.get(key) else extra["menuId"]
    return f"{key}-{_counter}"


def test_the_eight_permissions_are_in_the_catalog_group_site_with_their_texts():
    h = start_site("memory")
    try:
        entries = [p for p in h.cli.builder.permissions.all() if p.group == "Site"]
        assert [(p.name, p.surface) for p in entries] == [
            ("site:read", "cli"), ("site:edit", "cli"), ("site:publish", "cli"), ("site:design", "cli"), ("site:forms", "cli"), ("site:admin", "cli"), ("site:scripts", "cli"), ("site:themes", "cli"),
        ]
        assert all(len(p.description) > 10 for p in entries)
    finally:
        h.dispose()


def test_every_admin_route_refuses_a_missing_session_a_role_without_site_read_and_a_role_without_its_permission(prot):
    global _counter
    p, d = prot
    site, page, menu, form, media, submission, redirect, version = (d[k] for k in ("site", "page", "menu", "form", "media", "submission", "redirect", "version"))
    read = ["reader", "editor", "publisher", "designer", "forms", "admin"]
    edit, publish, forms, admin = ["editor"], ["publisher"], ["forms"], ["admin"]

    def bump(make: Any) -> Any:
        def body() -> Any:
            global _counter
            _counter += 1
            return make(_counter)

        return body

    s = site["id"]
    # The routes that change data come last in the list, so a delete does not hide a later route
    routes: list[tuple[str, str, Any, list[str]]] = [
        ("get", "/info", None, read),
        ("get", "/catalog", None, read),
        ("get", "/stats", None, read),
        ("get", "/sites", None, read),
        ("get", f"/sites/{s}", None, read),
        ("get", f"/sites/{s}/pages", None, read),
        ("get", f"/pages/{page['id']}", None, read),
        ("get", f"/pages/{page['id']}/revisions", None, read),
        ("get", f"/pages/{page['id']}/revisions/1", None, read),
        ("post", f"/sites/{s}/bundle", {"draft": True}, read),
        ("post", f"/sites/{s}/bundle", {"publish": [site["homePageId"]]}, publish),
        ("get", f"/sites/{s}/versions", None, read),
        ("get", f"/versions/{version['id']}", None, read),
        ("get", f"/sites/{s}/menus", None, read),
        ("get", f"/menus/{menu['id']}", None, read),
        ("get", f"/sites/{s}/forms", None, read),
        ("get", f"/forms/{form['id']}", None, read),
        ("get", f"/sites/{s}/media", None, read),
        ("get", f"/media/{media['id']}", None, read),
        ("get", f"/media/{media['id']}/usage", None, read),
        ("get", f"/sites/{s}/redirects", None, read),
        ("get", f"/forms/{form['id']}/submissions", None, forms),
        ("get", f"/forms/{form['id']}/submissions/export", None, forms),
        ("get", f"/versions/{version['id']}/export", None, admin),
        ("post", "/sites", {"name": "More", "pathPrefix": "/more"}, admin),
        ("post", f"/sites/{s}/pages", {"title": "New"}, edit),
        ("put", f"/pages/{page['id']}", {"revision": 99, "title": "x"}, edit),
        ("post", f"/pages/{page['id']}/move", {"parentId": None}, edit),
        ("post", f"/pages/{page['id']}/duplicate", None, edit),
        ("post", f"/pages/{page['id']}/revisions/1/restore", None, edit),
        # Python never renders: /publish answers 409 render_on_client to a role that may publish (a status that is neither 401 nor 403)
        ("post", f"/sites/{s}/publish", {"publish": [], "unpublish": []}, publish),
        ("post", f"/versions/{version['id']}/activate", None, publish),
        ("post", f"/sites/{s}/menus", {"name": "M2", "items": []}, edit),
        ("put", f"/menus/{menu['id']}", {"name": "M3"}, edit),
        ("post", f"/sites/{s}/forms", {"name": "F2", "fields": [{"name": "a", "label": "A", "type": "text"}]}, edit),
        ("put", f"/forms/{form['id']}", {"name": "F3"}, edit),
        ("patch", f"/submissions/{submission['id']}", {"status": "read"}, forms),
        ("put", f"/media/{media['id']}", {"alt": "new alt"}, edit),
        ("post", f"/sites/{s}/redirects", {"fromPath": "/r", "toPath": "/about"}, publish),
        ("put", f"/sites/{s}", bump(lambda n: {"footerText": f"f{n}"}), ["designer"]),
        ("put", f"/sites/{s}", bump(lambda n: {"hosts": [f"h{n}.example.com"]}), admin),
        ("put", f"/sites/{s}", bump(lambda n: {"pathPrefix": f"/q{n}"}), admin),
        # deletes
        ("delete", f"/redirects/{redirect['id']}", None, publish),
        ("delete", f"/submissions/{submission['id']}", None, forms),
        ("delete", f"/media/{media['id']}", None, edit),
        ("delete", f"/forms/{form['id']}", None, edit),
        ("delete", f"/menus/{menu['id']}", None, edit),
        ("delete", f"/pages/{page['id']}", None, edit),
        ("delete", f"/versions/{version['id']}", None, admin),
        ("delete", f"/sites/{s}", None, admin),
    ]
    for method, path, make_body, allowed in routes:
        label = f"{method} {path} {'varying' if callable(make_body) else make_body}"

        def nxt() -> Any:
            return make_body() if callable(make_body) else make_body

        assert (label, p.call(method, path, None, nxt()).status_code) == (label, 401)
        for role in ROLES:
            status = p.call(method, path, p.tokens[role], nxt()).status_code
            may_do = role == "everything" or role in allowed
            if may_do:
                assert (label, role, status in (401, 403)) == (label, role, False)
            else:
                assert (label, role, status) == (label, role, 403)


def test_put_site_checks_the_permission_per_changed_field_addresses_need_site_admin_the_rest_site_design(prot):
    p, d = prot
    site = d["site"]
    extra = {"menuId": d["menu"]["id"], "mediaId": d["media"]["id"]}
    sid = site["id"]

    def put(role: str, key: str) -> Any:
        current = p.call("get", f"/sites/{sid}", p.tokens["everything"]).json()
        return p.call("put", f"/sites/{sid}", p.tokens[role], {key: different(current, key, extra)})

    for key in ["name", "title", "description", "language", "footerText", "theme", "logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId"]:
        if key == "language":
            continue  # needs a language tag, tested below
        refused = [put("admin", key), put("editor", key), put("forms", key), put("publisher", key), put("reader", key)]
        assert (key, [r.status_code for r in refused]) == (key, [403, 403, 403, 403, 403])
        assert (key, refused[0].json()["field"]) == (key, key)
        assert (key, put("designer", key).status_code) == (key, 200)
    assert p.call("put", f"/sites/{sid}", p.tokens["designer"], {"language": "ro"}).status_code == 200
    assert p.call("put", f"/sites/{sid}", p.tokens["admin"], {"language": "de"}).status_code == 403
    for key in ["pathPrefix", "hosts", "baseUrl", "indexable"]:
        designer = put("designer", key)
        assert (key, designer.status_code, designer.json()["field"]) == (key, 403, key)
        assert (key, put("editor", key).status_code) == (key, 403)
        assert (key, put("admin", key).status_code) == (key, 200)

    # a mixed change needs both
    def mixed() -> dict:
        global _counter
        _counter += 1
        return {"title": f"t{_counter}", "indexable": not p.call("get", f"/sites/{sid}", p.tokens["everything"]).json()["indexable"]}

    assert p.call("put", f"/sites/{sid}", p.tokens["designer"], mixed()).status_code == 403
    assert p.call("put", f"/sites/{sid}", p.tokens["admin"], mixed()).status_code == 403
    assert p.call("put", f"/sites/{sid}", p.tokens["everything"], mixed()).status_code == 200


def test_a_change_that_leaves_a_value_as_it_is_needs_no_permission_for_that_field(prot):
    p, d = prot
    sid = d["site"]["id"]
    current = p.call("get", f"/sites/{sid}", p.tokens["everything"]).json()
    res = p.call("put", f"/sites/{sid}", p.tokens["reader"], {"title": current["title"], "indexable": current["indexable"]})
    assert res.status_code == 200
    assert res.json()["revision"] == current["revision"]


def test_a_menu_in_use_also_needs_site_design_to_be_edited_a_menu_not_in_use_needs_only_site_edit(prot):
    p, d = prot
    sid, mid = d["site"]["id"], d["menu"]["id"]
    assert p.call("put", f"/menus/{mid}", p.tokens["editor"], {"name": "Free"}).status_code == 200
    p.call("put", f"/sites/{sid}", p.tokens["designer"], {"headerMenuId": mid})
    assert p.call("put", f"/menus/{mid}", p.tokens["editor"], {"name": "In use"}).status_code == 403
    assert p.call("put", f"/menus/{mid}", p.tokens["everything"], {"name": "In use"}).status_code == 200


def test_a_draft_bundle_needs_site_read_a_publishing_bundle_site_publish(prot):
    p, d = prot
    sid = d["site"]["id"]
    assert p.call("post", f"/sites/{sid}/bundle", p.tokens["reader"], {"draft": True}).status_code == 200
    assert p.call("post", f"/sites/{sid}/bundle", p.tokens["reader"], {"publish": []}).status_code == 403
    assert p.call("post", f"/sites/{sid}/bundle", p.tokens["publisher"], {"publish": []}).status_code == 200


def test_publishing_on_the_server_is_refused_with_render_on_client_after_the_permission_check(prot):
    """Python only: /publish never renders; a role without site:publish is told 403 first, one with it 409 render_on_client."""
    p, d = prot
    sid = d["site"]["id"]
    body = {"publish": [d["site"]["homePageId"]]}
    assert p.call("post", f"/sites/{sid}/publish", p.tokens["editor"], body).status_code == 403
    res = p.call("post", f"/sites/{sid}/publish", p.tokens["publisher"], body)
    assert (res.status_code, res.json()["code"]) == (409, "render_on_client")
    # the client path works for the publisher
    assert publish_as(p, p.tokens["publisher"], sid, [d["site"]["homePageId"]]).status_code == 201
    # and is refused to a reader at the bundle step
    assert p.call("post", f"/sites/{sid}/versions", p.tokens["reader"], {"stamp": "x", "publish": [], "files": [], "routes": []}).status_code == 403


def test_submissions_are_the_only_data_a_reader_cannot_see_the_forms_list_and_counts_are_readable_the_submissions_are_not(prot):
    p, d = prot
    fid = d["form"]["id"]
    assert p.call("get", f"/forms/{fid}", p.tokens["reader"]).json()["submissionCount"] == 1
    assert p.call("get", f"/forms/{fid}/submissions", p.tokens["reader"]).status_code == 403
    assert p.call("get", f"/forms/{fid}/submissions", p.tokens["forms"]).status_code == 200


def test_public_routes_need_no_session_uploads_and_the_form_post_the_admin_api_and_other_paths_do(prot):
    p, d = prot
    media, form = d["media"], d["form"]
    c = p.client
    assert c.get(media["url"]).status_code == 200
    post = c.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "again"}, headers={"Accept": "application/json"})
    assert (post.status_code, post.json()) == (201, {"ok": True})
    # not public: anything else under the site API
    assert c.get(f"{ADMIN}/sites").status_code == 401
    assert c.get("/api/v1/qd/commands").status_code == 401
    assert c.get(f"{PUBLIC}/nothing").status_code == 404
    # a visitor with the wrong token is still a visitor on the public routes
    assert c.get(media["url"], headers={"Authorization": "Bearer nope"}).status_code < 500
    assert p.tokens["none"]


def test_published_pages_are_served_without_a_session_the_unpublished_and_the_unknown_are_not(prot):
    p, _ = prot
    home = p.client.get("/demo")
    assert home.status_code == 200
    assert "<!doctype html>" in home.text
    assert p.client.get("/demo/nothing").status_code == 404


def test_terminal_commands_carry_the_permissions_of_their_actions(prot):
    p, _ = prot
    cli = p.h.cli
    site = cli.registry.find_processor("site")

    def perms(name: str) -> dict:
        return {x.command: x.required_permissions for x in next(x for x in site.processors if x.command == name).processors}

    assert perms("sites") == {"list": ["site:read"], "show": ["site:read"], "create": ["site:admin"], "set": ["site:read"], "rm": ["site:admin"], "check-address": ["site:read"]}
    pages = perms("pages")
    assert pages["list"] == pages["show"] == pages["revisions"] == ["site:read"]
    assert pages["publish"] == pages["unpublish"] == ["site:publish"]
    assert pages["create"] == pages["set"] == pages["mv"] == pages["cp"] == pages["rm"] == pages["restore"] == ["site:edit"]
    parts = perms("parts")
    assert parts["list"] == parts["show"] == parts["usage"] == ["site:read"] and parts["rm"] == ["site:edit"]
    assert perms("versions") == {"list": ["site:read"], "show": ["site:read"], "activate": ["site:publish"], "rm": ["site:admin"], "export": ["site:admin"]}
    assert perms("redirects") == {"list": ["site:read"], "add": ["site:publish"], "rm": ["site:publish"]}
    forms = perms("forms")
    assert forms["list"] == ["site:read"] and forms["submissions"] == forms["export"] == ["site:forms"] and forms["rm"] == ["site:edit"]
    themes = perms("themes")
    assert themes["list"] == themes["show"] == themes["apply"] == themes["add"] == themes["preview"] == themes["export"] == ["site:read"]
    assert themes["install"] == themes["download"] == themes["rm"] == ["site:themes"]
    media = perms("media")
    assert media["list"] == ["site:read"] and media["link"] == media["rm"] == ["site:edit"]
    actions = perms("actions")
    assert actions["list"] == actions["recipes"] == actions["stats"] == actions["usage"] == ["site:read"]
    assert actions["add"] == actions["set"] == actions["enable"] == actions["disable"] == actions["remove"] == actions["test"] == ["site:edit"]
    assert perms("automations") == {"list": ["site:read"], "set": ["site:edit"], "remove": ["site:edit"], "test": ["site:edit"]}
    sub = sub_permissions(cli, "site")
    assert sub["publish"] == ["site:publish"] and sub["export"] == ["site:admin"]
    assert run_command(p.client, cli, "site sites list", p.tokens["none"]).status == 403
    assert run_command(p.client, cli, "site sites list", p.tokens["reader"]).status == 200
    assert run_command(p.client, cli, "site forms submissions x", p.tokens["reader"]).status == 403


def test_p4_parts_reading_needs_read_writing_needs_edit_and_403_comes_before_the_lookup_header_and_footer_are_design(prot):
    p, d = prot
    site, menu, tokens = d["site"], d["menu"], p.tokens
    everything, call = tokens["everything"], p.call
    header = call("post", f"/sites/{site['id']}/parts", everything,
                  {"kind": "header", "name": "H", "document": {"version": 1, "blocks": [{"id": "m1", "type": "menu", "settings": {"menu": menu["id"]}}]}}).json()
    shared = call("post", f"/sites/{site['id']}/parts", tokens["editor"], {"kind": "shared", "name": "S"}).json()
    assert header.get("id") and shared.get("id")
    missing = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    for part_id in (header["id"], shared["id"], missing):
        for method, path, body in (("put", f"/parts/{part_id}", {"revision": 1, "name": "x"}), ("post", f"/parts/{part_id}/duplicate", None),
                                   ("delete", f"/parts/{part_id}", None)):
            for role in ("reader", "publisher", "designer", "forms", "admin"):
                res = call(method, path, tokens[role], body)
                assert [method, path, role, res.status_code] == [method, path, role, 403]
    assert call("post", f"/sites/{site['id']}/parts", tokens["reader"], {"kind": "shared", "name": "R"}).status_code == 403
    for path in (f"/sites/{site['id']}/parts", f"/parts/{header['id']}", f"/parts/{header['id']}/usage"):
        assert [path, call("get", path, tokens["reader"]).status_code] == [path, 200]
    # a missing part is 404 for someone who may edit
    assert call("put", f"/parts/{missing}", tokens["editor"], {"revision": 1}).status_code == 404
    # header and footer parts are design: an editor may not create, change, copy or delete them
    assert call("post", f"/sites/{site['id']}/parts", tokens["editor"], {"kind": "footer", "name": "F"}).status_code == 403
    assert call("put", f"/parts/{header['id']}", tokens["editor"], {"revision": 1, "name": "Z"}).status_code == 403
    assert call("post", f"/parts/{header['id']}/duplicate", tokens["editor"]).status_code == 403
    assert call("delete", f"/parts/{header['id']}", tokens["editor"]).status_code == 403
    # the other kinds are content: edit is enough
    assert call("put", f"/parts/{shared['id']}", tokens["editor"], {"revision": 1, "name": "S2"}).status_code == 200
    copy = call("post", f"/parts/{shared['id']}/duplicate", tokens["editor"])
    assert copy.status_code == 201
    assert call("delete", f"/parts/{copy.json()['id']}", tokens["editor"]).status_code == 204
    # the site's own choice is design too
    assert call("put", f"/sites/{site['id']}", tokens["editor"], {"header": header["id"]}).status_code == 403
    assert call("put", f"/sites/{site['id']}", tokens["designer"], {"header": header["id"]}).status_code == 200
    # a menu shown by a header part (the site's or not) is design as well: change and delete need it
    assert call("put", f"/menus/{menu['id']}", tokens["editor"], {"name": "Renamed"}).status_code == 403
    assert call("delete", f"/menus/{menu['id']}", tokens["editor"]).status_code == 403
    assert call("put", f"/menus/{menu['id']}", everything, {"name": "Renamed"}).status_code == 200
    # order of checks of the site update: the permission before any validation (403 before 400)
    assert call("put", f"/sites/{site['id']}", tokens["editor"], {"theme": "no"}).status_code == 403
    assert call("put", f"/sites/{site['id']}", tokens["editor"], {"header": 5}).status_code == 403
    assert call("put", f"/sites/{site['id']}", tokens["designer"], {"theme": "no"}).status_code == 400


def test_a_form_post_on_a_protected_server_and_a_block_id_in_the_page_still_work(prot):
    p, d = prot
    site, form = d["site"], d["form"]
    everything = p.tokens["everything"]
    page = p.call("post", f"/sites/{site['id']}/pages", everything, {
        "title": "Contact", "slug": "contact", "document": {"version": 1, "blocks": [form_block("cf", form["id"])]},
    }).json()
    res = publish_as(p, everything, site["id"], [site["homePageId"], page["id"]])
    assert res.status_code == 201, res.text
    res = p.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x", "_page": "/contact", "_block": "cf"}, follow_redirects=False)
    assert (res.status_code, res.headers["location"]) == (303, "/demo/contact#cf-sent")


def test_a_build_upload_checks_site_publish_before_its_body_is_read(prot):
    p, d = prot
    big = '{"stamp":"x","files":[],"routes":[],"pad":"' + "a" * (28 * 1024 * 1024) + '"}'

    def post(token):
        return p.client.post(f"{ADMIN}/sites/{d['site']['id']}/versions", content=big,
                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    reader = post(p.tokens["reader"])
    assert [reader.status_code, reader.json()["code"]] == [403, "forbidden"]
    assert post(p.tokens["publisher"]).status_code == 413
