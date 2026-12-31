"""The flow steps and events of the site plugin beyond the first five (port of ``site-flows-content``, ``site-flows-submissions``, ``site-flows-scope`` and
``site-loops`` of the Node plugin): the steps for pages, blocks, menus, media, texts, submissions and maintenance; the events ``site:page-unpublished``,
``site:publish-failed``, ``site:media-added``, ``site:page-not-found`` and ``site:published`` with its ``cause``; the guard that keeps a flow scoped to a site
inside it (``out_of_scope``), read from the RUNNING version; the permission of every step (403); and the loop guard: what a step raises is one hop deeper
than its run, with its correlation id, so a flow that changes what starts it is stopped."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from qodalis_server_abstractions import FlowStepError
from qodalis_server_flows import QdFlowsBuilder, SYSTEM_CALLER

from .site_helpers import ADMIN, PNG, PUBLIC, Api, doc, form_block, publish, publish_on_client, start_site, upload

ALL = ["site:read", "site:edit", "site:design", "site:publish", "site:forms", "site:admin", "files:read"]


def flow_def(nodes, permissions, scope=None):
    ids = [n[0] for n in nodes]
    return {"schema": 1, "permissions": permissions, **({"scope": {"plugin": "site", "id": scope}} if scope else {}),
            "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, *({"id": i, "type": t, "config": c} for i, t, c in nodes), {"id": "done", "type": "control.end", "config": {}}],
            "edges": [{"id": "e0", "from": "trigger", "to": ids[0], "port": "out"},
                      *({"id": f"e{n + 1}", "from": i, "to": ids[n + 1] if n + 1 < len(ids) else "done", "port": "out"} for n, i in enumerate(ids))]}


class Rig:
    def __init__(self, kind: str = "memory"):
        self.flows = QdFlowsBuilder().use_memory().set_console_dir(False).build()
        self.h = start_site(kind, also=[self.flows])
        self.a = Api(self.h)
        self.seen: list = []  # every site event as the bus delivered it (with hops and correlation id)

        async def collect(event):
            self.seen.append(event)

        self.h.cli.event_bus.subscribe("site:*", collect)
        self.n = 0

    def dispose(self):
        self.h.dispose()

    def call(self, coro_fn):
        return self.h.client.portal.call(coro_fn)

    def run(self, nodes, permissions, scope=None, name=None):
        self.n += 1

        async def go():
            service = self.flows.service
            flow = await service.create(SYSTEM_CALLER, {"name": name or f"f{self.n}", "definition": flow_def(nodes, permissions, scope)})
            try:
                await service.publish(SYSTEM_CALLER, flow["id"], {})
            except Exception as err:  # noqa: BLE001
                raise AssertionError(f"{nodes[0][1]}: {err} {getattr(err, 'issues', None) or getattr(err, 'details', None)}") from None
            started = await service.start_run(flow["id"], {}, SYSTEM_CALLER)
            return await service.wait_for_run(SYSTEM_CALLER, started["runId"], 10_000, poll_ms=10)

        return self.call(go)

    def step(self, step_type, config, permissions=None, scope=None):
        return self.run([("s", step_type, config)], permissions if permissions is not None else ALL, scope)

    def events(self, kind, wait=0.05):
        time.sleep(wait)
        return [e for e in self.seen if e.type == kind]

    def put_file(self, path, data):
        files = self.h.cli.builder.file_storage_provider

        async def go():
            await files.mkdir(path.rsplit("/", 1)[0] or "/", True)
            await files.write_file(path, data)

        self.call(go)


@pytest.fixture(params=["memory", "sqlite"])
def rig(request):
    r = Rig(request.param)
    yield r
    r.dispose()


@pytest.fixture
def mem():
    r = Rig("memory")
    yield r
    r.dispose()


def text_block(block_id, body):
    return {"id": block_id, "type": "richText", "settings": {"body": body, "align": "left", "width": "normal"}}


def code_of(result):
    return (result["status"], (result.get("error") or {}).get("code"))


FORM_FIELDS = [{"name": "who", "label": "Name", "type": "text", "required": True}, {"name": "message", "label": "Message", "type": "textarea"},
               {"name": "estimate", "label": "Estimate", "type": "number", "setByFlow": True}]


def make_form(rig, site_id, name="Guestbook"):
    return rig.a.post(f"/sites/{site_id}/forms", {"name": name, "fields": FORM_FIELDS, "publicFields": ["who"]}).json()


def submit(rig, form_id, **data):
    rig.h.client.post(f"{PUBLIC}/forms/{form_id}", data=data, follow_redirects=False)
    return rig.a.get(f"/forms/{form_id}/submissions?size=50").json()["items"]


# ------------------------------------------------------------------------------------------------------------------------------------------------------ the list

STEP_PERMISSIONS = {
    "site.publish": ["site:publish"], "site.page.unpublish": ["site:publish"], "site.rebuild": ["site:publish"], "site.theme.apply": ["site:design"],
    "site.submission.mark": ["site:forms"], "site.submission.get": ["site:forms"], "site.submission.set_status": ["site:forms"],
    "site.submission.update": ["site:forms"], "site.submission.delete": ["site:forms"],
    "site.page.create": ["site:edit"], "site.page.update": ["site:edit"], "site.page.duplicate": ["site:edit"], "site.page.delete": ["site:edit"],
    "site.block.set": ["site:edit"], "site.menu.set_item": ["site:edit"], "site.media.add": ["site:edit", "files:read"], "site.setting.set": ["site:edit"],
    "site.maintenance.set": ["site:admin"],
}


def test_the_eighteen_steps_are_listed_with_their_group_and_permissions(mem):
    steps = {s["type"]: s for s in mem.h.client.get("/api/v1/qd/flows/steps").json()}
    for kind, permissions in STEP_PERMISSIONS.items():
        assert steps[kind]["group"] == "Site" and steps[kind]["available"], kind
        assert steps[kind]["requiredPermissions"] == permissions, kind
    assert steps["site.submission.set_status"]["configSchema"]["properties"]["status"]["enum"] == ["new", "read", "approved", "rejected", "spam", "done"]
    assert steps["site.submission.mark"]["configSchema"]["properties"]["status"]["enum"] == ["read", "spam", "approved"]
    # a flow that does not grant what a step lists cannot be published
    with pytest.raises(Exception) as err:
        mem.call(lambda: _publish_without(mem))
    assert getattr(err.value, "code", "") == "invalid_definition"


async def _publish_without(rig):
    draft = await rig.flows.service.create(SYSTEM_CALLER, {"name": "no-grant", "definition": flow_def([("c", "site.page.create", {"site": "x", "title": "X"})], [])})
    return await rig.flows.service.publish(SYSTEM_CALLER, draft["id"], {})


# ------------------------------------------------------------------------------------------------------------------------------------------------------ pages

def test_pages_create_update_duplicate_and_delete_and_a_flow_scoped_to_another_site_is_refused(rig):
    a = rig.a
    site = a.site(pathPrefix="/p")
    other = a.site(name="Other", pathPrefix="/o")
    made = rig.step("site.page.create", {"site": site["id"], "title": "News", "document": {"version": 1, "blocks": [text_block("intro", "Hello")]}}, ["site:edit"])
    assert made["status"] == "completed"
    news = next(p for p in a.get(f"/sites/{site['id']}/pages?size=50").json()["items"] if p["title"] == "News")
    assert (news["path"], news["state"]) == ("/news", "draft")
    changed = rig.step("site.page.update", {"site": site["id"], "page": "/news", "title": "Latest news", "seoTitle": "Latest", "blocks": {"intro": {"body": "Closed on Monday"}}}, ["site:edit"])
    assert changed["status"] == "completed", changed
    page = a.get(f"/pages/{news['id']}").json()
    assert (page["title"], page["seo"]["title"]) == ("Latest news", "Latest")
    assert "Closed on Monday" in str(page["document"])
    assert page["revision"] == 3  # the fields, then the block: two saves
    bad = rig.step("site.page.update", {"page": news["id"], "blocks": {"nope": {"body": "x"}}}, ["site:edit"])
    assert code_of(bad) == ("failed", "config_error")
    assert code_of(rig.step("site.page.update", {"page": news["id"], "blocks": {"intro": "x"}}, ["site:edit"])) == ("failed", "config_error")
    assert rig.step("site.page.duplicate", {"page": news["id"]}, ["site:edit"])["status"] == "completed"
    assert a.get(f"/sites/{site['id']}/pages?size=50").json()["total"] == 3
    assert rig.step("site.page.delete", {"site": site["id"], "page": "/news"}, ["site:edit"])["status"] == "completed"
    assert a.get(f"/sites/{site['id']}/pages?size=50").json()["total"] == 2
    # the home page cannot be deleted: a step error that carries the service's words
    home = rig.step("site.page.delete", {"page": site["homePageId"]}, ["site:edit"])
    assert home["status"] == "failed" and "home page" in home["error"]["message"]
    # unknown page
    assert code_of(rig.step("site.page.delete", {"site": site["id"], "page": "/ghost"}, ["site:edit"])) == ("failed", "config_error")
    assert code_of(rig.step("site.page.delete", {"page": "ghost-id"}, ["site:edit"])) == ("failed", "config_error")
    # scoped to another site
    foreign = rig.step("site.page.create", {"site": other["id"], "title": "Sneaky"}, ["site:edit"], scope=site["id"])
    assert code_of(foreign) == ("failed", "out_of_scope")
    assert a.get(f"/sites/{other['id']}/pages?size=50").json()["total"] == 1


def test_block_set_changes_a_block_of_a_page_or_of_a_shared_part_and_menu_set_item_adds_changes_and_removes(mem):
    a = mem.a
    site = a.site(pathPrefix="/p")
    part = a.post(f"/sites/{site['id']}/parts", {"kind": "shared", "name": "Bar", "document": {"version": 1, "blocks": [text_block("bar", "Open")]}}).json()
    assert mem.step("site.block.set", {"part": part["id"], "block": "bar", "fields": {"body": "Closed"}}, ["site:edit"])["status"] == "completed"
    assert "Closed" in str(a.get(f"/parts/{part['id']}").json()["document"])
    page = a.page(site["id"], title="About", slug="about", document=doc(("b1", "About us")))
    assert mem.step("site.block.set", {"site": site["id"], "page": "/about", "block": "b1", "fields": {"body": "New"}}, ["site:edit"])["status"] == "completed"
    assert "New" in str(a.get(f"/pages/{page['id']}").json()["document"])
    for config in ({"block": "b1", "fields": {"body": "x"}}, {"page": page["id"], "block": "missing", "fields": {"body": "x"}}):
        assert code_of(mem.step("site.block.set", config, ["site:edit"])) == ("failed", "config_error"), config
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    assert mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "add", "label": "Home", "url": "/"}, ["site:edit"])["status"] == "completed"
    assert mem.step("site.menu.set_item", {"site": site["id"], "menu": menu["id"], "op": "add", "label": "Docs", "url": "https://example.com/docs"}, ["site:edit"])["status"] == "completed"
    assert mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "add", "label": "About", "url": "/about", "position": 0}, ["site:edit"])["status"] == "completed"
    assert mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "set", "label": "Docs", "newLabel": "Documentation"}, ["site:edit"])["status"] == "completed"
    items = a.get(f"/menus/{menu['id']}").json()["items"]
    assert [i["label"] for i in items] == ["About", "Home", "Documentation"]
    assert items[0]["link"] == {"type": "page", "pageId": page["id"]}  # a path is read as the page of the site
    assert code_of(mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "add", "label": "Home", "url": "/"}, ["site:edit"])) == ("failed", "step_error")  # 409 item_exists
    assert code_of(mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "remove", "label": "Nope"}, ["site:edit"])) == ("failed", "config_error")
    assert code_of(mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "add", "label": "X"}, ["site:edit"])) == ("failed", "config_error")
    assert code_of(mem.step("site.menu.set_item", {"site": site["id"], "menu": "Nope", "op": "add", "label": "X", "url": "/"}, ["site:edit"])) == ("failed", "config_error")
    assert mem.step("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "remove", "label": "Home"}, ["site:edit"])["status"] == "completed"
    assert [i["label"] for i in a.get(f"/menus/{menu['id']}").json()["items"]] == ["About", "Documentation"]


# ------------------------------------------------------------------------------------------------------------------------------------------------------ media

def test_media_add_links_a_file_of_files_and_raises_site_media_added_once_and_an_upload_raises_it_too(rig):
    a = rig.a
    site = a.site(pathPrefix="/p")
    rig.put_file("/data/photos/team.png", PNG)
    bare = rig.step("site.media.add", {"site": site["id"], "path": "/data/photos/team.png"}, ["site:edit", "files:read"])
    assert code_of(bare) == ("failed", "config_error")  # a picture needs a description
    assert rig.events("site:media-added") == []
    ok = rig.step("site.media.add", {"site": site["id"], "path": "/data/photos/team.png", "alt": "The team"}, ["site:edit", "files:read"])
    assert ok["status"] == "completed"
    again = rig.step("site.media.add", {"site": site["id"], "path": "/data/photos/team.png", "alt": "The team"}, ["site:edit", "files:read"])
    assert again["status"] == "completed"
    added = rig.events("site:media-added")
    assert len(added) == 1
    d = added[0].data
    assert (d["siteId"], d["siteName"], d["path"], d["name"], d["contentType"], d["how"]) == (site["id"], "Demo", "/data/photos/team.png", "team.png", "image/png", "link")
    assert a.get(f"/sites/{site['id']}/media").json()["total"] == 1
    assert code_of(rig.step("site.media.add", {"site": site["id"], "path": "/data/photos/ghost.png", "alt": "x"}, ["site:edit", "files:read"]))[0] == "failed"
    assert upload(a, site["id"], PNG, "up.png").status_code == 201
    hows = [e.data["how"] for e in rig.events("site:media-added")]
    assert hows == ["link", "upload"]


# ------------------------------------------------------------------------------------------------------------------------------------------------------ texts and maintenance

def test_setting_set_sets_a_named_text_and_maintenance_set_puts_one_site_in_maintenance(rig):
    a = rig.a
    site = a.site(pathPrefix="/p")
    other = a.site(name="Other", pathPrefix="/o")
    publish(a, site["id"], [site["homePageId"]])
    publish(a, other["id"], [other["homePageId"]])
    done = rig.step("site.setting.set", {"site": site["id"], "name": "hours", "value": "9 to 5"}, ["site:edit"])
    assert done["status"] == "completed"
    assert [(t["name"], t["value"]) for t in a.get(f"/sites/{site['id']}/texts").json()["items"]] == [("hours", "9 to 5")]
    assert code_of(rig.step("site.setting.set", {"site": site["id"], "name": "Bad Name", "value": "x"}, ["site:edit"])) == ("failed", "config_error")
    assert code_of(rig.step("site.setting.set", {"site": site["id"], "name": " ", "value": "x"}, ["site:edit"])) == ("failed", "config_error")
    assert rig.h.client.get("/p").status_code == 200
    on = rig.step("site.maintenance.set", {"site": site["id"], "on": True, "message": "Back at noon <b>"}, ["site:admin"])
    assert on["status"] == "completed"
    down = rig.h.client.get("/p")
    assert (down.status_code, down.headers["retry-after"]) == (503, "300")
    assert "Back at noon &lt;b&gt;" in down.text
    assert rig.h.client.get("/o").status_code == 200
    assert rig.step("site.maintenance.set", {"site": site["id"], "on": False}, ["site:admin"])["status"] == "completed"
    assert rig.h.client.get("/p").status_code == 200
    assert rig.step("site.maintenance.set", {"site": site["id"], "on": True}, ["site:admin"])["status"] == "completed"
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] == {"message": ""}


# ------------------------------------------------------------------------------------------------------------------------------------------------------ submissions

def test_submission_steps_get_set_status_update_mark_and_delete_with_the_status_event(rig):
    a = rig.a
    site = a.site(pathPrefix="/p")
    form = make_form(rig, site["id"])
    sub = submit(rig, form["id"], who="Ada")[0]
    got = rig.step("site.submission.get", {"submission": sub["id"]}, ["site:forms"])
    assert got["status"] == "completed"
    assert code_of(rig.step("site.submission.get", {"submission": "nope"}, ["site:forms"])) == ("failed", "config_error")
    assert code_of(rig.step("site.submission.get", {"submission": " "}, ["site:forms"])) == ("failed", "config_error")
    assert rig.step("site.submission.set_status", {"submission": sub["id"], "status": "approved"}, ["site:forms"])["status"] == "completed"
    changed = rig.events("site:submission-status-changed")
    assert len(changed) == 1
    assert {k: changed[0].data[k] for k in ("siteId", "formId", "formName", "submissionId", "status", "previousStatus")} == {
        "siteId": site["id"], "formId": form["id"], "formName": "Guestbook", "submissionId": sub["id"], "status": "approved", "previousStatus": "new"}
    assert rig.step("site.submission.mark", {"submission": sub["id"], "status": "read"}, ["site:forms"])["status"] == "completed"
    assert rig.step("site.submission.mark", {"submission": sub["id"], "status": "approved"}, ["site:forms"])["status"] == "completed"
    assert a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["status"] == "approved"
    # a field set by a flow is written by site.submission.update only
    ok = rig.step("site.submission.update", {"submission": sub["id"], "values": {"estimate": 290}}, ["site:forms"])
    assert ok["status"] == "completed"
    assert a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["data"] == {"who": "Ada", "estimate": "290"}
    assert code_of(rig.step("site.submission.update", {"submission": sub["id"], "values": {"who": "Mallory"}}, ["site:forms"])) == ("failed", "config_error")
    assert code_of(rig.step("site.submission.update", {"submission": sub["id"], "values": {"estimate": "lots"}}, ["site:forms"])) == ("failed", "config_error")
    assert a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["data"]["who"] == "Ada"
    assert rig.step("site.submission.delete", {"submission": sub["id"]}, ["site:forms"])["status"] == "completed"
    assert a.get(f"/forms/{form['id']}/submissions").json()["total"] == 0


# ------------------------------------------------------------------------------------------------------------------------------------------------------ scope

def test_every_site_step_refuses_another_site_than_the_one_its_flow_is_scoped_to_and_the_running_version_decides(mem):
    a = mem.a
    mine = a.site(name="Mine", pathPrefix="/m")
    theirs = a.site(name="Theirs", pathPrefix="/t")
    page = a.page(theirs["id"], title="Offer", slug="offer", document=doc(("b1", "Hi")))
    part = a.post(f"/sites/{theirs['id']}/parts", {"kind": "shared", "name": "Bar", "document": {"version": 1, "blocks": [text_block("bar", "Open")]}}).json()
    menu = a.post(f"/sites/{theirs['id']}/menus", {"name": "Main", "items": []}).json()
    form = make_form(mem, theirs["id"])
    submission = submit(mem, form["id"], who="Ada")[0]["id"]
    mem.put_file("/data/pic.png", PNG)
    steps = [
        ("site.publish", {"site": theirs["id"]}), ("site.page.unpublish", {"site": theirs["id"], "page": page["id"]}),
        ("site.theme.apply", {"site": theirs["id"], "theme": "base"}), ("site.rebuild", {"site": theirs["id"]}),
        ("site.submission.mark", {"submission": submission, "status": "read"}), ("site.submission.get", {"submission": submission}),
        ("site.submission.set_status", {"submission": submission, "status": "approved"}), ("site.submission.update", {"submission": submission, "values": {"estimate": 1}}),
        ("site.submission.delete", {"submission": submission}),
        ("site.page.create", {"site": theirs["id"], "title": "X"}), ("site.page.update", {"page": page["id"], "title": "Y"}),
        ("site.page.update", {"site": theirs["id"], "page": "/offer", "title": "Y"}),
        ("site.page.duplicate", {"page": page["id"]}), ("site.page.delete", {"page": page["id"]}),
        ("site.block.set", {"page": page["id"], "block": "b1", "fields": {"body": "z"}}), ("site.block.set", {"part": part["id"], "block": "bar", "fields": {"body": "z"}}),
        ("site.menu.set_item", {"site": theirs["id"], "menu": menu["id"], "op": "add", "label": "L", "url": "https://example.com"}),
        ("site.media.add", {"site": theirs["id"], "path": "/data/pic.png", "alt": "x"}),
        ("site.setting.set", {"site": theirs["id"], "name": "x", "value": "y"}), ("site.maintenance.set", {"site": theirs["id"], "on": True}),
    ]
    assert {t for t, _ in steps} >= set(STEP_PERMISSIONS)
    for kind, config in steps:
        result = mem.step(kind, config, ALL, scope=mine["id"])
        assert (kind, *code_of(result)) == (kind, "failed", "out_of_scope"), result
    # nothing of the other site changed
    site = a.get(f"/sites/{theirs['id']}").json()
    assert (site["activeVersionId"], site["maintenance"], site.get("texts") or {}) == (None, None, {})
    assert a.get(f"/pages/{page['id']}").json()["title"] == "Offer"
    assert a.get(f"/sites/{theirs['id']}/pages?size=50").json()["total"] == 2
    assert a.get(f"/forms/{form['id']}/submissions").json()["total"] == 1
    assert a.get(f"/sites/{theirs['id']}/media").json()["total"] == 0
    assert mem.events("site:media-added") == []
    # a flow scoped to the site itself works there
    assert mem.step("site.setting.set", {"site": mine["id"], "name": "x", "value": "y"}, ALL, scope=mine["id"])["status"] == "completed"
    # a flow scoped to a plugin other than site, or to nothing, is not held to a site
    assert mem.step("site.setting.set", {"site": theirs["id"], "name": "x", "value": "y"}, ALL)["status"] == "completed"


def test_the_scope_is_the_one_of_the_running_version_not_of_the_draft(mem):
    a = mem.a
    mine = a.site(name="Mine", pathPrefix="/m")
    theirs = a.site(name="Theirs", pathPrefix="/t")

    async def go():
        service = mem.flows.service
        own = await service.create(SYSTEM_CALLER, {"name": "widen", "definition": flow_def([("s", "site.maintenance.set", {"site": theirs["id"], "on": True})], ALL, scope=mine["id"])})
        await service.publish(SYSTEM_CALLER, own["id"], {})
        draft = await service.get(SYSTEM_CALLER, own["id"])
        await service.save_draft(SYSTEM_CALLER, own["id"], {"definition": {**draft["definition"], "scope": {"plugin": "site", "id": theirs["id"]}}, "expectedRevision": draft["draftRevision"]})
        assert (await service.scope_of(own["id"], 1)) == {"plugin": "site", "id": mine["id"]}
        assert (await service.scope_of(own["id"])) == {"plugin": "site", "id": theirs["id"]}
        assert (await service.scope_of(own["id"], 99)) == {"plugin": "site", "id": theirs["id"]}  # no such version: the flow's own
        assert (await service.scope_of("nope")) is None
        started = await service.start_run(own["id"], {}, SYSTEM_CALLER)
        return await service.wait_for_run(SYSTEM_CALLER, started["runId"], 10_000, poll_ms=10)

    result = mem.call(go)
    assert code_of(result) == ("failed", "out_of_scope")
    assert a.get(f"/sites/{theirs['id']}").json()["maintenance"] is None


# ------------------------------------------------------------------------------------------------------------------------------------------------------ permissions

def test_every_step_checks_its_permission_again_for_the_runs_identity_403(mem):
    a = mem.a
    site = a.site(name="Mine", pathPrefix="/m")
    page = a.page(site["id"], title="Offer", slug="offer", document=doc(("b1", "Hi")))
    part = a.post(f"/sites/{site['id']}/parts", {"kind": "shared", "name": "Bar", "document": {"version": 1, "blocks": [text_block("bar", "Open")]}}).json()
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    form = make_form(mem, site["id"])
    sub = submit(mem, form["id"], who="Ada")[0]["id"]
    mem.put_file("/data/pic.png", PNG)
    configs = {
        "site.publish": {"site": site["id"]}, "site.page.unpublish": {"site": site["id"], "page": page["id"]}, "site.rebuild": {"site": site["id"]},
        "site.theme.apply": {"site": site["id"], "theme": "base"}, "site.submission.mark": {"submission": sub, "status": "read"},
        "site.submission.get": {"submission": sub}, "site.submission.set_status": {"submission": sub, "status": "approved"},
        "site.submission.update": {"submission": sub, "values": {"estimate": 1}}, "site.submission.delete": {"submission": sub},
        "site.page.create": {"site": site["id"], "title": "X"}, "site.page.update": {"page": page["id"], "title": "Y"}, "site.page.duplicate": {"page": page["id"]},
        "site.page.delete": {"page": page["id"]}, "site.block.set": {"part": part["id"], "block": "bar", "fields": {"body": "z"}},
        "site.menu.set_item": {"site": site["id"], "menu": menu["id"], "op": "add", "label": "L", "url": "/"},
        "site.media.add": {"site": site["id"], "path": "/data/pic.png", "alt": "x"}, "site.setting.set": {"site": site["id"], "name": "x", "value": "y"},
        "site.maintenance.set": {"site": site["id"], "on": True},
    }
    assert set(configs) == set(STEP_PERMISSIONS)
    steps = {s.type: s for s in mem.h.plugin.flow_steps["steps"]}
    for kind, config in configs.items():
        # the run holds every permission the step lists but one: a step that lists two (media.add) is refused for the missing one too
        for missing in STEP_PERMISSIONS[kind]:
            held = [p for p in ALL if p != missing]
            ctx = SimpleNamespace(config=config, flow={"id": "f", "name": "f", "version": 1},
                                  caller=SimpleNamespace(user_name="flow:f", user_id="flow:f", permissions=held, flow=None))
            with pytest.raises(FlowStepError) as err:
                mem.call(lambda: steps[kind].execute(ctx))
            assert err.value.code == "step_error" and "forbidden" in err.value.message, (kind, missing, err.value.code, err.value.message)
    # nothing changed
    assert a.get(f"/pages/{page['id']}").json()["title"] == "Offer"
    assert a.get(f"/forms/{form['id']}/submissions").json()["total"] == 1
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] is None


# ------------------------------------------------------------------------------------------------------------------------------------------------------ events

def test_events_page_unpublished_and_publish_failed_with_their_fields_and_published_has_a_cause(rig):
    a = rig.a
    site = a.site(pathPrefix="/p")
    page = a.page(site["id"], title="Offer", slug="offer", document=doc(("b1", "x")))
    publish(a, site["id"], [site["homePageId"], page["id"]])
    published = rig.events("site:published")
    assert [e.data["cause"] for e in published] == ["person"] and published[0].hops == 0
    res = publish_on_client(a, site["id"], [], [page["id"]])
    assert res.status_code == 201
    gone = rig.events("site:page-unpublished")
    assert len(gone) == 1
    assert {k: gone[0].data[k] for k in ("siteId", "siteName", "pageId", "title", "path", "versionId")} == {
        "siteId": site["id"], "siteName": "Demo", "pageId": page["id"], "title": "Offer", "path": "/offer", "versionId": res.json()["id"]}
    # a publish that fails: an upload that does not match the bundle (a stale stamp) is a failed publish, a refused request (no body) is not
    bad = a.post(f"/sites/{site['id']}/versions", {"stamp": "old", "publish": [], "unpublish": [], "files": [], "routes": []})
    assert bad.status_code == 409
    failed = rig.events("site:publish-failed")
    assert len(failed) == 1
    assert (failed[0].data["siteId"], failed[0].data["code"]) == (site["id"], "stale") and failed[0].data["error"]
    assert a.post(f"/sites/{site['id']}/versions", [1]).status_code == 400
    assert len(rig.events("site:publish-failed")) == 1
    # the publish route of this server does not render: a refusal, not a failed publish
    assert a.post(f"/sites/{site['id']}/publish", {"publish": []}).status_code == 409
    assert len(rig.events("site:publish-failed")) == 1


def test_page_not_found_is_sampled_once_a_minute_per_address_ten_a_minute_per_site_and_none_for_files(mem):
    a = mem.a
    site = a.site(pathPrefix="/p")
    other = a.site(name="Other", pathPrefix="/o")
    publish(a, site["id"], [site["homePageId"]])
    publish(a, other["id"], [other["homePageId"]])
    for _ in range(3):
        assert mem.h.client.get("/p/old-offer", headers={"Referer": "https://example.com/x"}).status_code == 404
    mem.h.client.get("/p/missing.png")
    mem.h.client.get("/p/other-gone")
    mem.h.client.head("/p/head-gone")
    found = mem.events("site:page-not-found", 0.1)
    assert [(e.data["siteId"], e.data["siteName"], e.data["path"], e.data["referrer"]) for e in found] == [
        (site["id"], "Demo", "/p/old-offer", "https://example.com/x"), (site["id"], "Demo", "/p/other-gone", "")]
    # ten per site per minute
    for n in range(15):
        mem.h.client.get(f"/p/many-{n}")
    assert len([e for e in mem.events("site:page-not-found", 0.1) if e.data["siteId"] == site["id"]]) == 10
    mem.h.client.get("/o/one-gone")
    assert [e.data["path"] for e in mem.events("site:page-not-found", 0.1) if e.data["siteId"] == other["id"]] == ["/o/one-gone"]
    mem.h.client.get("/p/" + "x" * 400)
    assert len(mem.events("site:page-not-found", 0.05)) == 11


def test_page_saved_says_duplicate_for_a_copy_and_every_site_event_in_the_catalogue_carries_site_id_and_site_name(mem):
    a = mem.a
    site = a.site(pathPrefix="/p")
    page = a.page(site["id"], title="About", slug="about", document=doc(("b1", "x")))
    assert a.post(f"/pages/{page['id']}/duplicate").status_code == 201
    assert [e.data["action"] for e in mem.events("site:page-saved")] == ["create", "duplicate"]
    declared = {e.type: e for e in mem.h.plugin.events}
    for kind in ("site:page-unpublished", "site:publish-failed", "site:media-added", "site:page-not-found", "site:published", "site:page-saved", "site:page-published",
                 "site:form-submitted", "site:submission-status-changed", "site:theme-applied", "site:address-changed"):
        assert {"siteId", "siteName"} <= set(declared[kind].schema["properties"]), kind
        assert {"siteId", "siteName"} <= set(declared[kind].sample), kind
        assert declared[kind].audience, kind
    assert "cause" in declared["site:published"].schema["properties"]
    assert {"mediaId", "path", "name", "contentType", "how"} <= set(declared["site:media-added"].schema["properties"])
    assert {"path", "referrer"} <= set(declared["site:page-not-found"].schema["properties"])
    assert {"error", "code"} <= set(declared["site:publish-failed"].schema["properties"])
    assert declared["site:action-pressed"].audience == {"permission": "site:edit"} and {"siteId", "siteName", "actionId", "fields", "visitor"} <= set(declared["site:action-pressed"].schema["properties"])
    assert "site:site-published" not in declared


# ------------------------------------------------------------------------------------------------------------------------------------------------------ loops

def test_what_a_step_raises_is_one_hop_deeper_than_its_run_with_its_correlation_id(mem):
    site = mem.a.site(pathPrefix="/p")
    seen: list = []
    service = mem.h.plugin.service
    original = service.options.publish_event

    async def record(event_type, data, chain=None):
        seen.append((event_type, chain))
        return await original(event_type, data, chain) if chain else await original(event_type, data)

    service.options.publish_event = record

    async def go():
        await service.with_flow({"hops": 3, "correlationId": "run-1"}, lambda: service.set_text(site["id"], "note", {"value": "x"}, SimpleNamespace(can=lambda p: True)))
        page = await service.with_flow({"hops": 3, "correlationId": "run-1"}, lambda: service.create_page(site["id"], {"title": "A"}, SimpleNamespace(can=lambda p: True, name=None)))
        await asyncio.sleep(0.05)
        await service.create_page(site["id"], {"title": "B"}, SimpleNamespace(can=lambda p: True, name=None))
        await asyncio.sleep(0.05)
        return page, service.cause_now()

    page, cause = mem.call(go)
    assert cause == "person"
    saved = [chain for kind, chain in seen if kind == "site:page-saved"]
    assert saved == [{"hops": 4, "correlationId": "run-1"}, None]
    delivered = [e for e in mem.events("site:page-saved") if e.data["pageId"] == page["id"]]
    assert (delivered[0].hops, delivered[0].correlation_id) == (4, "run-1")


def test_a_flow_that_changes_what_starts_it_is_stopped_by_the_loop_guard(mem):
    a = mem.a
    site = a.site(name="Loop", pathPrefix="/l")
    page = a.page(site["id"], title="About", slug="about", document=doc(("b1", "x")))
    definition = {
        "schema": 1, "permissions": ["site:edit"],
        "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "site:page-saved", "filter": f"data.siteId == '{site['id']}'"}},
                  {"id": "u", "type": "site.page.update", "config": {"page": "{{ trigger.data.pageId }}", "seoDescription": "looped"}},
                  {"id": "done", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "u", "port": "out"}, {"id": "e2", "from": "u", "to": "done", "port": "out"}]}

    async def start():
        flow = await mem.flows.service.create(SYSTEM_CALLER, {"name": "loop", "definition": definition})
        await mem.flows.service.publish(SYSTEM_CALLER, flow["id"], {})
        await mem.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
        return flow["id"]

    flow_id = mem.call(start)
    assert a.put(f"/pages/{page['id']}", {"revision": 1, "title": "About us"}).status_code == 200  # one save of a person: the first event, at hop 0

    def runs():
        return mem.call(lambda: mem.flows.service.runs(SYSTEM_CALLER, {"flow": flow_id, "size": 100}))["total"]

    deadline = time.time() + 8
    last, stable = -1, 0
    while time.time() < deadline and stable < 15:
        time.sleep(0.1)
        now = runs()
        stable = stable + 1 if now == last else 0
        last = now
    assert 2 <= last <= 8, last  # it ran, and the guard stopped it: at most MAX_TRIGGER_HOPS runs
    saved = [e for e in mem.seen if e.type == "site:page-saved" and e.data["pageId"] == page["id"]]
    assert max(e.hops for e in saved) >= 2 and max(e.hops for e in saved) <= 8
    assert len({e.correlation_id for e in saved if e.hops > 0}) == 1  # the whole chain is one correlation


def test_values_the_schema_cannot_judge_are_config_errors_when_the_step_runs(mem):
    """A template renders to anything: the step checks the statuses and operations again (a flow that was published with a template)."""
    site = mem.a.site(pathPrefix="/p")
    steps = {s.type: s for s in mem.h.plugin.flow_steps["steps"]}
    caller = SimpleNamespace(user_name="flow:f", user_id="flow:f", permissions=ALL, flow=None)

    def execute(kind, config):
        ctx = SimpleNamespace(config=config, flow={"id": "f", "name": "f", "version": 1}, caller=caller)
        with pytest.raises(FlowStepError) as err:
            mem.call(lambda: steps[kind].execute(ctx))
        return err.value

    assert execute("site.submission.mark", {"submission": "s", "status": "rejected"}).code == "config_error"
    assert execute("site.submission.set_status", {"submission": "s", "status": "bogus"}).code == "config_error"
    assert execute("site.menu.set_item", {"site": site["id"], "menu": "Main", "op": "dance", "label": "X"}).code == "config_error"
    assert execute("site.block.set", {"page": "p", "block": "b", "fields": "text"}).code == "config_error"
    assert execute("site.page.update", {"page": "p", "blocks": ["x"]}).code == "config_error"
