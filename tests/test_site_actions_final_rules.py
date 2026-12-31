"""The final rules of the site actions (Node addendum 16): recipe params masked without ``flows:read``, the press origin compared whole (scheme, host, port), removing
an action (every flow that starts from it switched off, undone when a later step fails, the recipe flows removed last), ``flow_unavailable`` before the visitor's
budget is used, the 303 target and the event's page only a live route, an event recipe whose effect needs a missing plugin.  Memory and SQLite."""

from __future__ import annotations

import itertools

import pytest

from qodalis_server_flows import SYSTEM_CALLER as FLOWS_SYSTEM

from .site_actions_helpers import FLOWS, HOST, World, caller
from .site_helpers import publish

KINDS = ["memory", "sqlite"]
_ips = itertools.count(1)


@pytest.fixture(params=KINDS)
def w(request):
    world = World(request.param)
    yield world
    world.dispose()


def reader() -> object:
    return caller(lambda p: p == "site:read")


def direct(w: World, aid: str, host: str, origin: str, scheme: str = "https") -> dict:
    """A press straight at the service, with the host the request came to, its scheme and the origin it sent (a new visitor each time)."""
    req = {"ip": f"10.0.{next(_ips) // 250}.{next(_ips) % 250}", "origin": origin, "referer": None, "host": host, "scheme": scheme, "userAgent": "t", "language": "en"}
    return w.call(lambda: w.service.actions.press(w.sid(), aid, {"_t": "5000"}, req))


def refused(outcome: dict) -> bool:
    return (outcome["ok"], outcome["status"], outcome["code"]) == (False, 403, "refused")


def set_site(w: World, **body) -> None:
    res = w.a.put(f"/sites/{w.sid()}", {**body, "revision": w.a.get(f"/sites/{w.sid()}").json()["revision"]})
    assert res.status_code == 200, res.text


# ------------------------------------------------------------------ 1. recipe params are masked without flows:read

def test_rule_1_what_a_recipe_was_given_is_shown_only_to_someone_who_may_read_flows(w):
    made = w.made(recipe="create-task", params={"project": "DEMO", "title": "Secret title"}, name="Task me")
    aid = made["action"]["id"]
    on_form = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "publish-failed", "params": {"do": "create-task", "project": "DEMO", "title": "Secret event title"},
                                                                 "target": {"kind": "event", "event": "site:publish-failed"}})
    assert on_form.status_code == 201, on_form.text
    svc = w.service.actions
    masked = {"id": "create-task", "params": {}, "masked": True}

    def check_action(view: dict) -> None:
        assert view["flow"]["recipe"] == masked and view["flow"]["title"] == "create a task"
        assert "Secret" not in str(view["flow"]) and "DEMO" not in str(view["flow"])

    check_action(w.call(lambda: svc.get(w.sid(), aid, reader())))
    check_action(next(a for a in w.call(lambda: svc.list(w.sid(), {}, reader()))["items"] if a["id"] == aid))
    shown = w.call(lambda: svc.get(w.sid(), aid, caller()))
    assert shown["flow"]["recipe"] == {"id": "create-task", "params": {"project": "DEMO", "title": "Secret title"}} and "masked" not in shown["flow"]["recipe"]
    assert shown["flow"]["title"] != "create a task"
    # the automations: the button's row and the event's row
    rows = w.call(lambda: svc.automations(w.sid(), {}, reader()))["items"]
    assert len(rows) == 2 and "Secret" not in str(rows) and "DEMO" not in str(rows)
    button = next(r for r in rows if r["kind"] == "action")
    event = next(r for r in rows if r["kind"] == "event")
    assert button["recipe"] == masked and button["then"] == {"text": "create a task"} and button["flow"]["title"] == "create a task"
    assert event["recipe"] == {"id": "publish-failed", "params": {}, "masked": True} and event["then"] == {"text": "create a task"} and event["flow"]["title"] == "create a task"
    full = w.call(lambda: svc.automations(w.sid(), {}, caller()))["items"]
    assert next(r for r in full if r["kind"] == "action")["recipe"]["params"]["title"] == "Secret title"
    assert "Secret title" in next(r for r in full if r["kind"] == "action")["then"]["text"]
    # a person who may edit but not read flows (changing the enabled state returns the same view)
    editor = caller(lambda p: p in ("site:read", "site:edit"))
    changed = w.call(lambda: svc.set_enabled(w.sid(), aid, {"enabled": False}, editor))
    check_action(changed)


# ------------------------------------------------------------------ 2. the origin is compared whole

def test_rule_2_hosts_count_with_the_port_of_the_request_https_always_http_only_for_an_http_request(w):
    made = w.made()
    aid = made["action"]["id"]
    set_site(w, hosts=["www.shop.test"])
    assert not refused(direct(w, aid, "www.shop.test:8443", "https://www.shop.test:8443"))
    # another port, another scheme, another host
    assert refused(direct(w, aid, "www.shop.test:8443", "https://www.shop.test"))
    assert refused(direct(w, aid, "www.shop.test:8443", "https://www.shop.test:9000"))
    assert refused(direct(w, aid, "www.shop.test:8443", "http://www.shop.test:8443", scheme="https"))
    assert not refused(direct(w, aid, "www.shop.test:8443", "http://www.shop.test:8443", scheme="http"))
    assert refused(direct(w, aid, "www.shop.test:8443", "https://evil.test:8443"))
    # no port on the request: the default ports are the same origin
    assert not refused(direct(w, aid, "www.shop.test", "https://www.shop.test"))
    assert not refused(direct(w, aid, "www.shop.test", "https://www.shop.test:443"))
    assert refused(direct(w, aid, "www.shop.test", "https://www.shop.test:8443"))
    assert refused(direct(w, aid, "www.shop.test", "http://www.shop.test"))
    assert not refused(direct(w, aid, "www.shop.test", "http://www.shop.test", scheme="http"))
    # a referer is read the same way when there is no origin
    req = {"ip": "10.9.9.9", "origin": None, "referer": "https://www.shop.test:8443/shop/x", "host": "www.shop.test", "scheme": "https", "userAgent": "t", "language": "en"}
    assert refused(w.call(lambda: w.service.actions.press(w.sid(), aid, {"_t": "5000"}, req)))


def test_rule_2_the_origin_of_the_base_url_counts_as_it_is_and_a_site_with_neither_takes_the_requests_origin(w):
    made = w.made()
    aid = made["action"]["id"]
    # no host, no base address: the origin of the host the request came to (any port it came to)
    assert not refused(direct(w, aid, "shop.example.com:8080", "https://shop.example.com:8080"))
    assert refused(direct(w, aid, "shop.example.com:8080", "https://shop.example.com"))
    assert refused(direct(w, aid, "shop.example.com:8080", "https://other.example.com:8080"))
    set_site(w, baseUrl="https://www.shop.test:9443")
    assert not refused(direct(w, aid, "10.0.0.1:80", "https://www.shop.test:9443"))
    assert refused(direct(w, aid, "10.0.0.1:80", "https://www.shop.test"))
    assert refused(direct(w, aid, "10.0.0.1:80", "http://www.shop.test:9443"))
    # the request's own host does not count any more
    assert refused(direct(w, aid, HOST, f"https://{HOST}"))


def test_rule_2_over_http_a_press_with_the_wrong_port_is_403_refused(w):
    made = w.made()
    aid = made["action"]["id"]
    assert w.press(aid, {"_t": "5000"}).status_code == 200
    res = w.press(aid, {"_t": "5000"}, headers={"Origin": f"https://{HOST}:8443"})
    assert (res.status_code, res.json()["ok"]) == (403, False)
    assert w.press(aid, {"_t": "5000"}, headers={"Origin": f"http://{HOST}"}).status_code == 200  # the request itself is http


# ------------------------------------------------------------------ 3/4. removing an action

def unscoped_flow(w: World, name: str, aid: str) -> dict:
    definition = w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}' && data.actionId == '{aid}'", permissions=["site:edit"])
    del definition["scope"]
    return w.system_flow(name, definition)


def enabled(w: World, flow_id: str) -> bool:
    return w.flow(flow_id)["enabled"] is True


def test_rule_3_every_flow_that_starts_from_the_action_is_switched_off_whatever_its_scope_and_the_recipe_flow_goes(w):
    made = w.made()
    aid = made["action"]["id"]
    scoped = w.system_flow("scoped-on-button", w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}' && data.actionId == '{aid}'", permissions=["site:edit"]))
    other = unscoped_flow(w, "unscoped-on-button", aid)
    assert enabled(w, scoped["id"]) and enabled(w, other["id"])
    unrelated = unscoped_flow(w, "unscoped-other", "some-other")
    assert w.a.delete(f"/sites/{w.sid()}/actions/{aid}").status_code == 204
    assert w.client.get(f"{FLOWS}/{made['flow']['id']}").status_code == 404
    assert not enabled(w, scoped["id"]) and not enabled(w, other["id"]) and enabled(w, unrelated["id"])
    # a flow of another scope is not the site's to remove: it stays, switched off; a person without flows:publish is refused first
    made2 = w.made()
    third = unscoped_flow(w, "another-unscoped", made2["action"]["id"])
    with pytest.raises(Exception) as err:
        w.call(lambda: w.service.actions.remove(w.sid(), made2["action"]["id"], {}, caller(lambda p: p != "flows:publish")))
    assert getattr(err.value, "status", None) == 403
    assert enabled(w, third["id"]) and w.a.get(f"/sites/{w.sid()}/actions/{made2['action']['id']}").status_code == 200


def test_rule_3_a_failed_switch_off_puts_the_flows_that_were_switched_off_back_and_nothing_else_changes(w):
    made = w.made()
    aid = made["action"]["id"]
    first = unscoped_flow(w, "first-on-button", aid)
    second = unscoped_flow(w, "second-on-button", aid)
    port = w.service.actions._port()
    original = port.set_enabled
    calls: list = []

    async def flaky(who, flow_id, value):
        calls.append((flow_id, value))
        if value is False and len([c for c in calls if c[1] is False]) == 3:
            raise RuntimeError("the flows plugin failed")
        return await original(who, flow_id, value)

    port.set_enabled = flaky
    try:
        with pytest.raises(RuntimeError):
            w.call(lambda: w.service.actions.remove(w.sid(), aid, {}, caller()))
    finally:
        del port.set_enabled
    assert enabled(w, first["id"]) and enabled(w, second["id"]) and enabled(w, made["flow"]["id"])
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").status_code == 200
    assert any(c[1] is True for c in calls)


def test_rule_4_when_the_action_cannot_be_taken_out_the_flows_are_switched_on_again(w):
    made = w.made()
    aid = made["action"]["id"]
    other = unscoped_flow(w, "on-button", aid)
    store = w.service.store
    original = store.save_site

    async def broken(*_a, **_k):
        raise RuntimeError("the store failed")

    store.save_site = broken
    try:
        with pytest.raises(RuntimeError):
            w.call(lambda: w.service.actions.remove(w.sid(), aid, {}, caller()))
    finally:
        del store.save_site
    assert store.save_site == original
    assert enabled(w, other["id"]) and enabled(w, made["flow"]["id"])
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").status_code == 200
    assert w.client.get(f"{FLOWS}/{made['flow']['id']}").status_code == 200


def test_rule_4_a_recipe_flow_that_cannot_be_removed_stays_switched_off_and_the_removal_still_succeeds(w):
    made = w.made()
    aid = made["action"]["id"]
    port = w.service.actions._port()
    warnings: list = []
    w.service._warn = warnings.append

    async def failing(*_a, **_k):
        raise RuntimeError("cannot remove")

    port.remove = failing
    try:
        assert w.a.delete(f"/sites/{w.sid()}/actions/{aid}").status_code == 204
    finally:
        del port.remove
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").status_code == 404
    assert w.client.get(f"{FLOWS}/{made['flow']['id']}").status_code == 200 and not enabled(w, made["flow"]["id"])
    assert any("could not be removed" in x for x in warnings)


# ------------------------------------------------------------------ 5. the flow is checked before the budget is used

def test_rule_5_a_press_refused_because_the_flow_is_off_does_not_cost_the_visitor_a_press(w):
    made = w.made()
    aid = made["action"]["id"]
    assert w.a.put(f"/sites/{w.sid()}/actions/{aid}", {**made["action"], "limit": {"perVisitor": 1}}).status_code == 200
    w.call(lambda: w.flows.service.set_enabled(FLOWS_SYSTEM, made["flow"]["id"], False))
    for _ in range(3):
        assert w.press(aid, {"_t": "5000"}).status_code == 503
    w.call(lambda: w.flows.service.set_enabled(FLOWS_SYSTEM, made["flow"]["id"], True))
    assert w.press(aid, {"_t": "5000"}).status_code == 200
    assert w.press(aid, {"_t": "5000"}).status_code == 429
    stats = w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]
    assert stats["total"] == 1 and stats["refused"] == 4


# ------------------------------------------------------------------ 6. the 303 target and the event's page are live routes

def test_rule_6_a_made_up_or_unpublished_page_sends_the_visitor_to_the_site_root_and_the_event_has_no_page(w):
    made = w.made()
    aid = made["action"]["id"]
    events: list = []
    original = w.service.emit

    async def record(name, site, data, *rest, **kw):
        if name == "site:action-pressed":
            events.append(data)
        return await original(name, site, data, *rest, **kw)

    w.service.emit = record
    try:
        html = {"Accept": "text/html"}
        assert w.press(aid, {"_page": "/made-up", "_t": "5000"}, html).headers["location"] == "/shop"
        # the pricing page exists but is not published
        assert w.press(aid, {"_page": "/pricing", "_t": "5000"}, html).headers["location"] == "/shop"
        # a Referer is read the same way
        assert w.press(aid, {"_t": "5000"}, {**html, "Referer": f"https://{HOST}/shop/nowhere"}).headers["location"] == "/shop"
        assert [e["pagePath"] for e in events] == ["", "", ""] and [e["pageId"] for e in events] == [None, None, None]
        publish(w.a, w.sid(), [w.site["homePageId"], w.page["id"]])
        events.clear()
        assert w.press(aid, {"_page": "/pricing", "_t": "5000"}, html).headers["location"] == "/shop/pricing"
        assert w.press(aid, {"_page": "/pricing/ghost", "_t": "5000"}, html).headers["location"] == "/shop"
        assert [e["pagePath"] for e in events] == ["/pricing", ""] and events[0]["pageId"] == w.page["id"] and events[1]["pageId"] is None
        # the honeypot answers as a press that worked, to the same live page only
        assert w.press(aid, {"_page": "/ghost", "website": "x"}, html).headers["location"] == "/shop"
    finally:
        del w.service.emit


# ------------------------------------------------------------------ 7. an event recipe whose effect needs a missing plugin

def test_rule_7_an_event_recipe_whose_effect_needs_a_missing_plugin_is_409_recipe_needs(w):
    res = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "publish-failed", "params": {"do": "email-me", "to": "me@example.com", "subject": "x", "message": "y"},
                                                             "target": {"kind": "event", "event": "site:publish-failed"}})
    assert (res.status_code, res.json()["code"]) == (409, "recipe_needs")
    assert any(n["plugin"] != "flows" and not n["installed"] for n in res.json()["needs"])
    # nothing was made
    assert w.call(lambda: w.service.actions.automations(w.sid(), {}, caller()))["total"] == 0
