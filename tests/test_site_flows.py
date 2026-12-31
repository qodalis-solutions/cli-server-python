"""Site flows, server side (port of ``site-flows.test.ts``): the events in the catalogue (every one with siteId and siteName), the steps ``site.publish``,
``site.page.unpublish``, ``site.rebuild`` and ``site.submission.mark`` (with the flows plugin; without it the site plugin is unchanged), flows scoped to a
site, and deleting a site disables them.  This server never renders: the three steps that build a version fail as the publish route does (``render_on_client``)."""

from __future__ import annotations

import time

import pytest

from qodalis_server_flows import QdFlowsBuilder, SYSTEM_CALLER

from .site_helpers import PUBLIC, Api, doc, form_block, publish, start_site

F = "/api/v1/qd/flows"
EVENTS = ["site:form-submitted", "site:published", "site:page-saved", "site:page-published", "site:theme-applied", "site:address-changed"]


def run_in(h, coro_fn):
    return h.client.portal.call(coro_fn)


def flow_of(nodes, permissions, **extra):
    names = [n[0] for n in nodes]
    return {"schema": 1, "permissions": permissions, **extra,
            "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, *({"id": i, "type": t, "config": c} for i, t, c in nodes), {"id": "done", "type": "control.end", "config": {}}],
            "edges": [{"id": "e0", "from": "trigger", "to": names[0], "port": "out"},
                      *({"id": f"e{n + 1}", "from": i, "to": names[n + 1] if n + 1 < len(names) else "done", "port": "out"} for n, i in enumerate(names))]}


class Rig:
    def __init__(self, with_flows: bool = True):
        self.flows = QdFlowsBuilder().use_memory().set_console_dir(False).build() if with_flows else None
        self.h = start_site("memory", also=[self.flows] if self.flows else ())
        self.a = Api(self.h)

    def dispose(self):
        self.h.dispose()

    def run(self, name, definition, caller=SYSTEM_CALLER):
        async def go():
            service = self.flows.service
            flow = await service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
            await service.publish(SYSTEM_CALLER, flow["id"], {})
            started = await service.start_run(flow["id"], {}, caller)
            return await service.wait_for_run(SYSTEM_CALLER, started["runId"], 10_000, poll_ms=10)

        return run_in(self.h, go)

    def events_of(self, kind):
        deadline = time.time() + 2
        while time.time() < deadline:
            time.sleep(0.02)
            found = [e["data"] for e in self.h.events if e["type"] == kind]
            if found:
                return found
        return []


@pytest.fixture
def rig():
    r = Rig()
    yield r
    r.dispose()


@pytest.fixture
def bare():
    r = Rig(with_flows=False)
    yield r
    r.dispose()


def test_the_six_events_are_declared_with_site_id_and_site_name(bare):
    declared = {e.type: e for e in bare.h.plugin.events}
    for kind in EVENTS:
        assert kind in declared, kind
        assert {"siteId", "siteName"} <= set(declared[kind].schema["properties"])
    assert {"formId", "formName", "submissionId", "data", "pagePath"} <= set(declared["site:form-submitted"].schema["properties"])


def test_the_events_are_raised_after_the_change_each_with_site_id_and_site_name(bare):
    a = bare.a
    site = a.site(name="Shop", pathPrefix="/shop")
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Contact", "fields": [{"name": "email", "label": "Email", "type": "text"}]}).json()
    page = a.page(site["id"], title="About", slug="about", document={"version": 1, "blocks": [form_block("b1", form["id"])]})
    assert a.put(f"/pages/{page['id']}", {"revision": 1, "title": "About us"}).status_code == 200
    publish(a, site["id"], [site["homePageId"], page["id"]])
    bare.h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"email": "ana@example.com", "_page": "/about"}, follow_redirects=False)
    theme = a.get(f"/sites/{site['id']}").json()["theme"]
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "radius": 4}}).status_code == 200
    assert a.put(f"/sites/{site['id']}", {"pathPrefix": "/store"}).status_code == 200
    seen = {kind: bare.events_of(kind) for kind in EVENTS}
    for kind in EVENTS:
        assert seen[kind], kind
        assert all(d["siteId"] == site["id"] for d in seen[kind])
    assert seen["site:published"][0]["siteName"] == "Shop" and seen["site:published"][0]["number"] == 1
    assert {d["action"] for d in seen["site:page-saved"]} >= {"create", "update"}
    assert sorted(d["path"] for d in seen["site:page-published"]) == ["/", "/about"]
    assert seen["site:form-submitted"][0] | {} == seen["site:form-submitted"][0]
    sent = seen["site:form-submitted"][0]
    assert (sent["siteName"], sent["formName"], sent["pagePath"], sent["data"]["email"]) == ("Shop", "Contact", "/about", "ana@example.com")
    assert seen["site:address-changed"][0]["pathPrefix"] == "/store" and seen["site:address-changed"][0]["previousPathPrefix"] == "/shop"
    assert seen["site:theme-applied"][0]["siteName"] == "Shop"
    # spam raises no form event
    before = len(seen["site:form-submitted"])
    bare.h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"email": "x", "website": "spam"}, follow_redirects=False)
    time.sleep(0.1)
    assert len([e for e in bare.h.events if e["type"] == "site:form-submitted"]) == before


def test_without_the_flows_plugin_the_site_plugin_works_and_a_delete_is_204(bare):
    site = bare.a.site()
    assert publish(bare.a, site["id"], [site["homePageId"]])["number"] == 1
    assert bare.h.client.get(f"{F}/steps").status_code == 404
    assert bare.a.delete(f"/sites/{site['id']}").status_code == 204


def test_the_steps_are_listed_with_their_group_permission_and_settings(rig):
    steps = {s["type"]: s for s in rig.h.client.get(f"{F}/steps").json()}
    for kind in ("site.publish", "site.page.unpublish", "site.rebuild", "site.theme.apply", "site.submission.mark"):
        assert steps[kind]["group"] == "Site" and steps[kind]["available"], kind
    assert steps["site.publish"]["requiredPermissions"] == ["site:publish"]
    assert steps["site.submission.mark"]["requiredPermissions"] == ["site:forms"]
    assert steps["site.theme.apply"]["requiredPermissions"] == ["site:design"]
    assert steps["site.theme.apply"]["configSchema"]["required"] == ["site", "theme"]
    assert steps["site.publish"]["configSchema"]["required"] == ["site"]


@pytest.mark.parametrize("step,config", [("site.publish", {"pages": ["/"], "note": "x"}), ("site.page.unpublish", {"page": "/"}), ("site.rebuild", {})])
def test_the_steps_that_build_a_version_fail_because_this_server_does_not_render(rig, step, config):
    site = rig.a.site(pathPrefix="/p")
    run = rig.run("build-" + step.replace(".", "-"), flow_of([("s", step, {"site": site["id"], **config})], ["site:publish"]))
    assert (run["status"], run["error"]["code"]) == ("failed", "step_error")
    assert "render" in run["error"]["message"].lower() or "client" in run["error"]["message"].lower()
    assert rig.a.get(f"/sites/{site['id']}/versions").json()["total"] == 0


def test_site_theme_apply_puts_a_bundled_theme_on_a_site_and_publishes_nothing(rig):
    site = rig.a.site(name="Shop", pathPrefix="/shop")
    first = rig.run("theme", flow_of([("t", "site.theme.apply", {"site": "Shop", "theme": "base", "chrome": "keep"})], ["site:design"]))
    assert first["status"] == "completed"
    bad = rig.run("theme-bad", flow_of([("t", "site.theme.apply", {"site": site["id"], "theme": "nope"})], ["site:design"]))
    assert bad["status"] != "completed"
    missing = rig.run("theme-missing", flow_of([("t", "site.theme.apply", {"site": site["id"], "theme": " "})], ["site:design"]))
    assert (missing["status"], missing["error"]["code"]) == ("failed", "config_error")
    assert rig.a.get(f"/sites/{site['id']}/versions").json()["items"] == []


def test_a_wrong_site_or_page_is_a_config_error_and_a_flow_without_the_permission_cannot_be_published(rig):
    site = rig.a.site(pathPrefix="/p")
    ghost = rig.run("ghost-site", flow_of([("p", "site.publish", {"site": "nope"})], ["site:publish"]))
    assert (ghost["status"], ghost["error"]["code"]) == ("failed", "config_error")
    page = rig.run("ghost-page", flow_of([("u", "site.page.unpublish", {"site": site["id"], "page": "/missing"})], ["site:publish"]))
    assert (page["status"], page["error"]["code"]) == ("failed", "config_error")

    async def go():
        draft = await rig.flows.service.create(SYSTEM_CALLER, {"name": "no-permission", "definition": flow_of([("p", "site.publish", {"site": site["id"]})], [])})
        return await rig.flows.service.publish(SYSTEM_CALLER, draft["id"], {})

    with pytest.raises(Exception) as err:
        run_in(rig.h, go)
    assert getattr(err.value, "code", "") == "invalid_definition"


def test_a_site_is_found_by_id_or_exact_name_and_a_page_by_id_or_path(rig):
    site = rig.a.site(name="Shop", pathPrefix="/shop")
    page = rig.a.page(site["id"], title="About", slug="about", document=doc(("b1", "About us")))

    async def go():
        service = rig.h.plugin.service
        return (await service.find_site(site["id"]))["id"], (await service.find_site("Shop"))["id"], await service.find_site("Nope"), \
            (await service.find_page(site["id"], "/about"))["id"], (await service.find_page(site["id"], page["id"]))["path"], await service.find_page(site["id"], "/x"), \
            await service.pages_to_publish(site["id"])

    by_id, by_name, none, by_path, path, missing, to_publish = run_in(rig.h, go)
    assert (by_id, by_name, none, by_path, path, missing) == (site["id"], site["id"], None, page["id"], "/about", None)
    assert set(to_publish) == {site["homePageId"], page["id"]}


def test_site_submission_mark_marks_a_submission_read_spam_or_approved_and_refuses_other_statuses(rig):
    site = rig.a.site(pathPrefix="/p")
    form = rig.a.post(f"/sites/{site['id']}/forms", {"name": "Contact", "fields": [{"name": "email", "label": "Email", "type": "text"}]}).json()
    rig.h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"email": "ana@example.com"}, follow_redirects=False)
    sub = rig.a.get(f"/forms/{form['id']}/submissions").json()["items"][0]
    done = rig.run("mark-read", flow_of([("m", "site.submission.mark", {"submission": sub["id"], "status": "spam"})], ["site:forms"]))
    assert done["status"] == "completed"
    assert rig.a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["status"] == "spam"

    async def bad():
        return await rig.flows.service.create(SYSTEM_CALLER, {"name": "mark-bad", "definition": flow_of([("m", "site.submission.mark", {"submission": sub["id"], "status": "rejected"})], ["site:forms"])})

    view = run_in(rig.h, bad)
    assert ("invalid_field", "status") in [(i["code"], i.get("field")) for i in view["issues"]]


def test_deleting_a_site_disables_its_flows_and_the_answer_says_how_many(rig):
    s1 = rig.a.site(name="One", pathPrefix="/one")
    s2 = rig.a.site(name="Two", pathPrefix="/two")

    def scoped(site_id):
        return flow_of([("s", "control.set", {"values": {"a": 1}})], [], scope={"plugin": "site", "id": site_id})

    async def go():
        service = rig.flows.service
        made = {}
        for name, definition in [("one-a", scoped(s1["id"])), ("one-b", scoped(s1["id"])), ("one-off", scoped(s1["id"])), ("two-a", scoped(s2["id"])),
                                 ("loose", flow_of([("s", "control.set", {"values": {"a": 1}})], []))]:
            flow = await service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
            await service.publish(SYSTEM_CALLER, flow["id"], {})
            await service.set_enabled(SYSTEM_CALLER, flow["id"], True)
            made[name] = flow["id"]
        await service.set_enabled(SYSTEM_CALLER, made["one-off"], False)
        return made

    made = run_in(rig.h, go)
    listed = rig.h.client.get(f"{F}?scope=site:{s1['id']}").json()
    assert listed["total"] == 3 and all(r["scope"] == {"plugin": "site", "id": s1["id"]} for r in listed["items"])
    assert rig.h.client.get(f"{F}?scope=nothing").status_code == 400
    res = rig.a.delete(f"/sites/{s1['id']}")
    assert (res.status_code, res.json()) == (200, {"disabledFlows": 2})

    def enabled(name):
        return rig.h.client.get(f"{F}/{made[name]}").json()["enabled"]

    assert (enabled("one-a"), enabled("one-b"), enabled("two-a"), enabled("loose")) == (False, False, True, True)
    assert rig.h.client.get(f"{F}?scope=site:{s1['id']}").json()["total"] == 3
    # a site without scoped flows is a 204 (the flows of Two are enabled: deleting it disables them, so it answers 200)
    s3 = rig.a.site(name="Three", pathPrefix="/three")
    assert rig.a.delete(f"/sites/{s3['id']}").status_code == 204
    assert rig.a.delete(f"/sites/{s2['id']}").json() == {"disabledFlows": 1}
