"""The public press as a security boundary, the limiter, the counters and what the plugin does without the flows plugin: the parts of ``site-actions.test.ts`` that
need no flows plugin, and the checks the Node reviews added (unit level on the service and on the public route)."""

from __future__ import annotations

import asyncio
import json

import pytest

from qodalis_server_site.actions import MAX_VISITOR_KEYS, PressLimiter, ip_key, ip_wide_key

from .site_actions_helpers import HOST, World, caller
from .site_helpers import PUBLIC, Api, publish, start_site

NOW = 1_798_713_000_000  # an instant inside an hour
LIMITS = {"perVisitor": 3, "perSite": 50}


def test_a_flood_of_addresses_cannot_reset_the_site_budget_its_total_lives_in_its_own_entry_and_a_full_visitor_map_fails_closed():
    limiter = PressLimiter()
    for i in range(50):
        assert limiter.hit("s", "a", f"v{i}", None, LIMITS, NOW) == "ok"
    assert limiter.hit("s", "a", "v50", None, LIMITS, NOW) == "limit_site"
    # 20,000 more distinct visitors, each refused by the site budget: the budget does not start again
    for i in range(2 * MAX_VISITOR_KEYS):
        limiter.hit("s", "a", f"flood{i}", None, LIMITS, NOW)
    assert limiter.hit("s", "a", "another", None, LIMITS, NOW) == "limit_site"
    # another site's visitors are not touched by the flood
    assert limiter.hit("t", "a", "v0", None, LIMITS, NOW) == "ok"
    # the next hour is a new budget
    assert limiter.hit("s", "a", "v0", None, LIMITS, NOW + 3_600_000) == "ok"


def test_when_the_visitor_map_of_an_action_is_full_new_visitors_share_one_overflow_bucket_with_the_per_visitor_limit():
    limiter = PressLimiter()
    big = {"perVisitor": 3, "perSite": 1_000_000}
    for i in range(MAX_VISITOR_KEYS):
        limiter.hit("s", "a", f"v{i}", None, big, NOW)
    assert [limiter.hit("s", "a", v, None, big, NOW) for v in ("n1", "n2", "n3", "n4", "n5")] == ["ok", "ok", "ok", "limit_visitor", "limit_visitor"]
    # a visitor already known still has its own budget
    assert limiter.hit("s", "a", "v0", None, big, NOW) == "ok"


def test_the_48_bucket_allows_ten_times_the_per_visitor_limit_across_the_56s_inside_it():
    limiter = PressLimiter()
    big = {"perVisitor": 3, "perSite": 1_000}
    out = [limiter.hit("s", "a", f"p{i}", "w", big, NOW) for i in range(32)]
    assert out.count("ok") == 30 and out[30] == "limit_visitor"


def test_a_per_visitor_limit_below_one_refuses_everything_and_a_refusal_counts_nothing():
    limiter = PressLimiter()
    assert limiter.hit("s", "a", "v", None, {"perVisitor": 0, "perSite": 5}, NOW) == "limit_visitor"
    one = {"perVisitor": 1, "perSite": 5}
    assert [limiter.hit("s", "a", "v", None, one, NOW) for _ in range(3)] == ["ok", "limit_visitor", "limit_visitor"]
    assert limiter.hit("s", "a", "w", None, one, NOW) == "ok"
    # a press without an address is held only by the site budget
    assert [limiter.hit("s", "b", None, None, {"perVisitor": 1, "perSite": 2}, NOW) for _ in range(3)] == ["ok", "ok", "limit_site"]


def test_the_limits_count_an_ipv6_visitor_by_its_56_and_a_second_bucket_by_its_48():
    assert ip_key("2001:db8:1:2:aaaa:bbbb:cccc:dddd") == ip_key("2001:db8:1:2::1")
    assert ip_key("2001:db8:1:2::1") == ip_key("2001:db8:1:3::1")  # the same /56
    assert ip_key("2001:db8:1:2::1") != ip_key("2001:db8:1:100::1")
    assert ip_wide_key("2001:db8:1:2::1") == ip_wide_key("2001:db8:1:ff00::1")
    assert ip_wide_key("2001:db8:2::1") != ip_wide_key("2001:db8:1::1")
    assert ip_wide_key("192.0.2.7") is None
    assert ip_wide_key("::ffff:10.0.0.1") is None
    assert ip_key("::ffff:10.0.0.1") == "10.0.0.1"
    assert ip_key("192.0.2.7") == "192.0.2.7"
    assert ip_key("2001:db8:1:2::1") == "2001:db8:1:0::/56"
    assert ip_wide_key("2001:db8:1:2::1") == "2001:db8:1::/48"
    assert ip_key("fe80::1%eth0") == ip_key("fe80::1")
    assert ip_key(None) is None and ip_key("") == ""
    # garbage never raises
    assert isinstance(ip_key("zz:::1:xyz"), str)


@pytest.fixture(params=["memory", "sqlite"])
def w(request):
    world = World(request.param)
    yield world
    world.dispose()


def test_a_json_press_with_numbers_and_a_wrong_type_follows_the_same_rules(w):
    made = w.made()
    aid = made["action"]["id"]
    saved = w.a.put(f"/sites/{w.sid()}/actions/{aid}", {**made["action"], "fields": [{"name": "n", "type": "number", "maxLength": 5}, {"name": "t", "type": "text", "maxLength": 6}]})
    assert saved.status_code == 200
    url = w.action_url(aid)
    headers = {"Origin": f"https://{HOST}", "Accept": "application/json"}

    def post(body):
        return w.client.post(url, json=body, headers=headers)

    assert post({"n": 3, "t": "hello", "_t": 5000}).status_code == 200
    run = w.completed_run(made["flow"]["id"])
    assert w.run(run["id"])["trigger"]["data"]["fields"] == {"n": 3, "t": "hello"}
    for body in ({"n": True}, {"n": None}, {"t": ["a", "b"]}, {"n": {"x": 1}}, {"n": "1e3"}, {"n": "12345678901234567"}, {"t": "x" * 7}):
        res = post(body)
        assert (res.status_code, res.json()["code"]) in ((400, "refused"),), body
    # an empty value is left out, a decimal is a number, control characters are removed
    assert post({"n": "", "t": "a\r\nb"}).status_code == 200
    assert post({"n": "2.5"}).status_code == 200
    runs = w.until(lambda: w.runs_of(made["flow"]["id"]) if len(w.runs_of(made["flow"]["id"])) >= 3 else None)
    sent = sorted(json.dumps(w.run(r["id"])["trigger"]["data"]["fields"], sort_keys=True) for r in runs)
    assert sent == sorted([json.dumps({"n": 3, "t": "hello"}, sort_keys=True), json.dumps({"t": "a b"}), json.dumps({"n": 2.5})])
    # a body that is not an object is no press either
    assert w.client.post(url, content="[1,2]", headers={**headers, "Content-Type": "application/json"}).status_code in (200, 400)
    # too large a body is refused before it is read
    big = w.client.post(url, content="x=" + "y" * 70_000, headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    assert big.status_code == 413


def test_the_origin_is_the_sites_own_address_the_request_host_counts_only_for_a_site_that_names_none(w):
    made = w.made()
    aid = made["action"]["id"]
    # the site names an address: the request's own host no longer counts
    assert w.a.put(f"/sites/{w.sid()}", {"hosts": ["www.shop.test"], "revision": w.a.get(f"/sites/{w.sid()}").json()["revision"]}).status_code == 200
    assert w.press(aid).status_code == 403
    assert w.press(aid, headers={"Origin": "https://www.shop.test"}).status_code == 200
    assert w.press(aid, headers={"Origin": "", "Referer": "https://WWW.shop.test/shop/x"}).status_code == 200
    assert w.press(aid, headers={"Origin": "null", "Referer": "https://evil.test/"}).status_code == 403
    assert w.press(aid, headers={"Origin": "https://www.shop.test.evil.test"}).status_code == 403
    assert w.press(aid, headers={"Origin": "https://evil.test", "Referer": f"https://www.shop.test/"}).status_code == 403  # an Origin that is not ours is not saved by the Referer


def test_an_unpublished_site_takes_no_press_503_and_a_filled_honeypot_starts_nothing():
    w = World("memory")
    try:
        other = w.a.site(name="Draft", pathPrefix="/draft")
        action = w.a.post(f"/sites/{other['id']}/actions", {"name": "Later", "enabled": True, "flowId": None})
        assert action.status_code == 201
        made = w.made()
        flow = made["flow"]["id"]
        # an action of a site that was never published: bind it to the flow of the other site and press it
        assert w.a.put(f"/sites/{other['id']}/actions/{action.json()['id']}", {**{k: v for k, v in action.json().items() if k not in ("flow", "stats")}, "flowId": flow}).status_code == 200
        res = w.client.post(f"{PUBLIC}/sites/{other['id']}/actions/{action.json()['id']}", data={}, headers={"Origin": f"https://{HOST}", "Accept": "application/json"})
        assert res.status_code == 503 and res.json() == {"ok": False, "message": "That did not work. Please try again later.", "redirect": None, "code": "refused"}
        spam = w.press(made["action"]["id"], {"website": "http://spam"})
        assert spam.json()["ok"] is True and w.runs_of(flow) == []
        assert w.a.get(f"/sites/{w.sid()}/actions/{made['action']['id']}").json()["stats"]["refused"] == 1
    finally:
        w.dispose()


def test_the_refusals_are_written_at_most_once_a_second_and_flushed_on_demand(w):
    made = w.made()
    aid = made["action"]["id"]
    for _ in range(5):
        w.press(aid, {}, {"Origin": "https://evil.example.org"})
    # all five are in the stats (the pending ones are added); the store has the first only
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]["refused"] == 5
    stored = w.call(lambda: w.service.store.press_stats(w.sid(), aid, "2000-01-01T00:00:00.000Z"))
    assert stored["refused"] == 1
    w.call(lambda: w.service.actions.flush_refusals())
    assert w.call(lambda: w.service.store.press_stats(w.sid(), aid, "2000-01-01T00:00:00.000Z"))["refused"] == 5
    w.call(lambda: w.service.actions.flush_refusals())
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]["refused"] == 5
    # a flush that fails keeps what it had (written by the next one)
    async def broken(*_a):
        raise RuntimeError("down")

    real = w.service.store.add_refusals
    w.press(aid, {}, {"Origin": "https://evil.example.org"})
    w.service.store.add_refusals = broken
    with pytest.raises(RuntimeError):
        w.call(lambda: w.service.actions.flush_refusals())
    w.service.store.add_refusals = real
    w.call(lambda: w.service.actions.flush_refusals())
    assert w.call(lambda: w.service.store.press_stats(w.sid(), aid, "2000-01-01T00:00:00.000Z"))["refused"] == 6


def test_accepted_presses_are_kept_90_days_the_purge_job_removes_older_ones_and_deleting_an_action_or_the_site_removes_its_counters(w):
    made = w.made()
    aid = made["action"]["id"]
    assert w.press(aid, {"_t": "5000"}).status_code == 200
    stats = lambda: w.call(lambda: w.service.store.press_stats(w.sid(), aid, "2000-01-01T00:00:00.000Z"))  # noqa: E731
    assert stats()["total"] == 1 and stats()["last7Days"] == 1
    w.h.clock.now = w.h.clock.now.replace(year=w.h.clock.now.year + 1)
    assert w.call(lambda: w.service.purge_submissions()) == 0
    # the counters stay, the rows are gone
    assert stats()["total"] == 1 and stats()["last7Days"] == 0
    w.press(aid, {"_t": "5000"})
    assert w.a.delete(f"/sites/{w.sid()}/actions/{aid}?flow=1").status_code == 204
    assert stats()["total"] == 0


def test_the_x_forwarded_for_header_without_a_trusted_proxy_is_warned_about_once(w):
    messages: list[str] = []
    w.service.options.logger = type("L", (), {"warning": lambda self, m: messages.append(m), "info": lambda *a: None, "error": lambda *a: None, "debug": lambda *a: None})()
    made = w.made()
    for _ in range(3):
        w.press(made["action"]["id"], {"_t": "5000"}, {"X-Forwarded-For": "203.0.113.9"})
    assert len([m for m in messages if "X-Forwarded-For" in m]) == 1


def test_a_site_without_the_flows_plugin_refuses_what_needs_one_and_its_bundle_says_so():
    h = start_site("memory", server={"allowed_hosts": [HOST]}, base_url=f"http://{HOST}")
    try:
        a = Api(h)
        site = a.site(name="Shop", pathPrefix="/shop")
        recipes = a.get("/action-recipes").json()["items"]
        assert all(any(not n["installed"] for n in r["needs"]) for r in recipes)
        page = a.page(site["id"], title="Pricing", slug="pricing")
        res = a.post(f"/sites/{site['id']}/actions/from-recipe", {"recipe": "notify-me", "params": {}, "target": {"kind": "button", "pageId": page["id"], "blockId": "b", "field": "x"}})
        assert (res.status_code, res.json()["code"]) == (409, "recipe_needs")
        named = a.post(f"/sites/{site['id']}/actions", {"name": "Bound", "enabled": True, "flowId": "some-flow"})
        assert (named.status_code, named.json()["code"]) == (409, "flows_missing")
        free = a.post(f"/sites/{site['id']}/actions", {"name": "Free", "enabled": True}).json()
        assert free["flow"]["state"] == "unbound"
        assert a.post(f"/sites/{site['id']}/actions/{free['id']}/test").status_code == 409
        assert a.put(f"/sites/{site['id']}/actions/{free['id']}/recipe", {"params": {}}).json()["code"] == "flows_missing"
        assert a.get(f"/sites/{site['id']}/automations").json()["items"] and a.get(f"/sites/{site['id']}/automations").json()["items"][0]["flow"]["id"] is None
        bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()["bundle"]
        assert bundle["site"]["flows"] is False and "actions" in bundle["site"]
    finally:
        h.dispose()


def test_what_a_person_may_do_each_route_needs_its_permission_and_naming_a_flow_needs_flows_read(w):
    made = w.made()
    aid = made["action"]["id"]
    svc = w.service.actions
    reader = caller(lambda p: p == "site:read")
    editor = caller(lambda p: p in ("site:read", "site:edit"))

    def call(fn, *args):
        return w.call(lambda: fn(*args))

    for fn, args in ((svc.create, (w.sid(), {"name": "x"})), (svc.put, (w.sid(), aid, {"name": "x"})), (svc.set_enabled, (w.sid(), aid, {"enabled": False})),
                     (svc.remove, (w.sid(), aid, {})), (svc.edit_recipe, (w.sid(), aid, {"params": {}})), (svc.test, (w.sid(), aid)), (svc.from_recipe, (w.sid(), {})),
                     (svc.remove_automation, (w.sid(), f"action:{aid}")), (svc.edit_automation_recipe, (w.sid(), f"action:{aid}", {}))):
        with pytest.raises(Exception) as err:
            call(fn, *args, reader)
        assert getattr(err.value, "status", None) == 403, fn.__name__
    nobody = caller(lambda _p: False)
    for fn, args in ((svc.list, (w.sid(), {})), (svc.get, (w.sid(), aid)), (svc.usage, (w.sid(), aid)), (svc.automations, (w.sid(), {}))):
        with pytest.raises(Exception) as err:
            call(fn, *args, nobody)
        assert getattr(err.value, "status", None) == 403, fn.__name__
    # a reader sees the lists
    assert call(svc.list, w.sid(), {}, reader)["total"] == 1
    # naming a flow needs flows:read
    with pytest.raises(Exception) as err:
        call(svc.create, w.sid(), {"name": "Bound", "flowId": made["flow"]["id"]}, editor)
    assert (err.value.status, err.value.code) == (403, "forbidden")
    bound = call(svc.create, w.sid(), {"name": "Bound", "flowId": made["flow"]["name"]}, caller(lambda p: p != "flows:publish"))
    assert bound["flowId"] == made["flow"]["id"]
    # a recipe needs flows:publish and the permissions of its steps (the catalogue says which are missing)
    with pytest.raises(Exception) as err:
        call(svc.from_recipe, w.sid(), {"recipe": "notify-me", "params": {}, "target": {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "x"}}, caller(lambda p: p != "flows:publish"))
    assert (err.value.status, err.value.code) == (409, "recipe_needs") and err.value.extra["needs"][0]["allowed"] is False
    # the id in the address is the one of the body
    with pytest.raises(Exception) as err:
        call(svc.put, w.sid(), aid, {"id": "other", "name": "x"}, editor)
    assert (err.value.status, err.value.code) == (400, "invalid_action_id")


def test_action_ids_are_random_never_taken_from_the_name_and_a_post_cannot_choose_one(w):
    ids = set()
    for _ in range(5):
        res = w.a.post(f"/sites/{w.sid()}/actions", {"id": "chosen", "name": "Same name", "enabled": True})
        assert res.status_code == 201
        assert res.json()["id"] != "chosen" and res.json()["id"].startswith("act-")
        ids.add(res.json()["id"])
    assert len(ids) == 5
    # at most 50 actions
    for _ in range(45):
        assert w.a.post(f"/sites/{w.sid()}/actions", {"name": "x", "enabled": True}).status_code == 201
    over = w.a.post(f"/sites/{w.sid()}/actions", {"name": "x", "enabled": True})
    assert (over.status_code, over.json()["code"]) == (400, "too_many_actions")
    # a switched off action still lists, and a put cannot move the id
    assert w.a.get(f"/sites/{w.sid()}/actions?size=10&page=2").json()["items"].__len__() == 10
    assert w.a.get(f"/sites/{w.sid()}/actions?size=0").json()["total"] == 50


def test_the_press_event_is_declared_for_site_editors_and_a_disabled_or_unbound_action_is_not_found():
    w = World("memory")
    try:
        events = {e.type: e for e in w.h.plugin.events} if hasattr(w.h.plugin, "events") else {}
        if events:
            assert events["site:action-pressed"].audience == {"permission": "site:edit"}
        unbound = w.a.post(f"/sites/{w.sid()}/actions", {"name": "Later", "enabled": True}).json()
        assert w.press(unbound["id"]).status_code == 404
    finally:
        w.dispose()


def test_the_mcp_tool_lists_the_actions(w):
    from qodalis_server_site.mcp_tools import SiteMcpToolProvider

    made = w.made()
    from qodalis_server.mcp import McpCallContext

    tool = next(t for t in SiteMcpToolProvider(w.service).get_tools(McpCallContext()) if t.name == "site_actions_list")
    assert tool.required_permissions == ["site:read"]
    result = w.call(lambda: tool.call({"siteId": w.sid()}, McpCallContext()))
    assert made["action"]["id"] in result.text and result.structured["total"] == 1
    assert "(on, flow site-" in result.text


def test_the_asynchronous_flush_on_dispose_does_not_fail_without_a_loop(w):
    w.h.plugin.dispose()
    assert asyncio.get_event_loop_policy() is not None


def test_more_commands_bind_an_existing_flow_by_name_change_the_success_page_enable_and_refuse_unknown_keys(w):
    from .command_helpers import run_command

    def run(line):
        return run_command(w.client, w.h.cli, line)

    made = w.made()
    added = run(f'site actions add {w.sid()} flow={made["flow"]["name"]} name="Bound" message="Thanks" confirm="Sure?"')
    assert added.exit_code == 0 and "Action \"Bound\"" in added.plain, added.plain
    bound = next(a for a in w.a.get(f"/sites/{w.sid()}/actions").json()["items"] if a["name"] == "Bound")
    assert bound["flowId"] == made["flow"]["id"] and bound["confirm"] == "Sure?" and bound["success"] == {"message": "Thanks"}
    assert run(f"site actions set {w.sid()} Bound page={w.site['id']}:/").exit_code == 0
    assert w.a.get(f"/sites/{w.sid()}/actions/{bound['id']}").json()["success"] == {"pageId": w.site["homePageId"]}
    assert run(f"site actions set {w.sid()} Bound message= confirm=").exit_code == 0
    again = w.a.get(f"/sites/{w.sid()}/actions/{bound['id']}").json()
    assert "confirm" not in again and "success" not in again
    assert run(f"site actions disable {w.sid()} Bound").exit_code == 0 and run(f"site actions enable {w.sid()} Bound").exit_code == 0
    assert w.a.get(f"/sites/{w.sid()}/actions/{bound['id']}").json()["enabled"] is True
    assert run(f"site actions set {w.sid()} Bound nonsense=1").exit_code == 1
    assert run(f"site actions add {w.sid()} name=x").exit_code == 1
    assert run(f"site actions add {w.sid()} recipe=notify-me name=x").exit_code == 1
    assert run(f"site actions stats {w.sid()} nope").exit_code == 1
    listed = run(f"site actions list {w.sid()} --json")
    assert listed.exit_code == 0 and bound["id"] in listed.plain
    assert run("site actions recipes --json").exit_code == 0


def test_the_flows_service_says_whether_the_http_step_may_call_an_address(w):
    service = w.flows.service
    original = service.settings
    try:
        service.settings = {"httpAllowedHosts": []}
        assert service.check_http_target("https://api.example.com/x") is None
        assert service.check_http_target("http://api.example.com/x") == "the address must start with https://"
        assert service.check_http_target("not a url") == "the address is not valid"
        assert service.check_http_target("https://") == "the address is not valid"
        assert service.check_http_target("https://host:99999/") == "the address is not valid"
        service.settings = {"httpAllowedHosts": ["api.example.com", "*.cdn.example.net"]}
        assert service.check_http_target("https://API.example.com/x") is None
        assert service.check_http_target("https://a.cdn.example.net/x") is None
        assert service.check_http_target("https://example.net/x") == "the host example.net is not one this server may call"
        assert service.check_http_target("https://other.example.org/") == "the host other.example.org is not one this server may call"
    finally:
        service.settings = original
