"""Buttons that start a flow: recipes, actions, the public press with its checks and limits, counters, automations, test runs.  Port of ``site-actions.test.ts`` of the
Node plugin (with its review 2 and 3 changes), run for real on the site, flows and tasks plugins in memory, on the memory and the SQLite store."""

from __future__ import annotations

import re

import pytest
from qodalis_server_databases import quote_table

from .site_actions_helpers import FLOWS, HOST, World, caller
from .site_helpers import STORES, publish

KINDS = STORES


@pytest.fixture(params=KINDS)
def w(request):
    world = World(request.param)
    yield world
    world.dispose()


def test_recipes_the_catalogue_says_what_each_needs_unknown_unmet_needs_and_bad_values_are_refused_with_their_codes(w):
    items = w.a.get("/action-recipes").json()["items"]
    assert [r["id"] for r in items] == ["email-me", "notify-me", "create-task", "call-url", "run-flow", "add-row", "entry-approved", "page-not-found", "publish-failed"]
    notify = next(r for r in items if r["id"] == "notify-me")
    assert all(n["installed"] for n in notify["needs"])
    assert any(not n["installed"] for n in next(r for r in items if r["id"] == "add-row")["needs"])
    target = {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}
    url = f"/sites/{w.sid()}/actions/from-recipe"
    assert w.a.post(url, {"recipe": "nope", "params": {}, "target": target}).json()["code"] == "recipe_unknown"
    needs = w.a.post(url, {"recipe": "add-row", "params": {}, "target": target})
    assert (needs.status_code, needs.json()["code"], len(needs.json()["needs"]) > 0) == (409, "recipe_needs", True)
    bad = w.a.post(url, {"recipe": "notify-me", "params": {"nonsense": "x"}, "target": target})
    assert (bad.status_code, bad.json()["code"], bad.json()["errors"][0]["field"]) == (400, "invalid_params", "nonsense")
    assert w.a.post(url, {"recipe": "notify-me", "params": {}, "target": {"kind": "button", "pageId": "zzz", "blockId": "b", "field": "x"}}).json()["code"] == "unknown_page"
    assert w.a.post(url, {"recipe": "notify-me", "params": {}, "target": {"kind": "nowhere"}}).json()["code"] == "invalid_target"
    assert w.a.post(url, {"recipe": "entry-approved", "params": {}, "target": target}).json()["code"] == "invalid_target"
    assert w.a.post(url, [1]).status_code == 400
    assert w.a.post(url, {"recipe": "notify-me", "params": [], "target": target}).json()["errors"][0]["field"] == "params"


def test_a_button_made_from_a_recipe_action_flow_and_link_a_press_starts_the_flow_with_the_fields_and_the_counters_follow(w):
    made = w.made(success={"type": "message", "text": "We will call you"}, confirm="Sure?")
    aid = made["action"]["id"]
    assert re.fullmatch(r"act-[0-9a-f]{12}", aid)
    assert made["link"] == {"type": "action", "actionId": aid}
    assert made["flow"]["name"].startswith("site-") and made["action"]["name"] == "Request a callback" and made["action"]["enabled"] is True
    flow = w.flow(made["flow"]["id"])
    assert flow["enabled"] is True and flow["recipe"]["recipe"] == "notify-me" and flow["recipe"]["params"] == {"message": "Someone wants a callback"}
    assert flow["scope"] == {"plugin": "site", "id": w.sid()}
    saved = w.a.put(f"/sites/{w.sid()}/actions/{aid}", {**made["action"], "fields": [{"name": "plan", "type": "text", "maxLength": 10}, {"name": "seats", "type": "number", "maxLength": 5}]})
    assert saved.status_code == 200, saved.text
    # the page shows the button as a form: the bundle carries the actions and says the server can start a flow
    w.set_blocks([{"id": "cta", "type": "hero", "settings": {"title": "Prices", "primaryLabel": "Call me", "primaryLink": {"type": "action", "actionId": aid, "values": {"plan": "pro"}}}}])
    bundle = w.a.post(f"/sites/{w.sid()}/bundle", {"publish": [w.site["homePageId"], w.page["id"]], "unpublish": []}).json()["bundle"]
    assert bundle["site"]["flows"] is True and [a["id"] for a in bundle["site"]["actions"]] == [aid]
    # a press
    ok = w.press(aid, {"plan": "pro", "seats": "3", "_page": "/pricing", "_t": "5000", "other": "dropped"})
    assert (ok.status_code, ok.json()) == (200, {"ok": True, "message": "We will call you", "redirect": None})
    run = w.completed_run(made["flow"]["id"])
    assert run
    data = w.run(run["id"])["trigger"]["data"]
    assert data["actionId"] == aid and data["actionName"] == "Request a callback" and data["pagePath"] == "" and data["fields"] == {"plan": "pro", "seats": 3}
    assert "addressHash" in data["visitor"] and "other" not in data["fields"]
    assert w.notified[-1]["title"] == "Request a callback" and w.notified[-1]["message"] == "Someone wants a callback"
    # the counters and the automations
    one = w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()
    assert one["stats"]["total"] == 1 and one["stats"]["last7Days"] == 1 and one["flow"]["state"] == "on" and one["flow"]["name"] == made["flow"]["name"]
    autos = w.a.get(f"/sites/{w.sid()}/automations").json()
    row = next(r for r in autos["items"] if r["kind"] == "action")
    assert row["enabled"] is True and row["editable"] == "recipe" and row["recipe"] == {"id": "notify-me", "params": {"message": "Someone wants a callback"}}
    assert row["when"] == {"kind": "action", "label": "Request a callback", "actionId": aid, "pageId": w.page["id"], "pageTitle": "Pricing"}
    assert row["then"] == {"text": "notify me in the Console"} and row["usedBy"] == [{"pageId": w.page["id"], "pageTitle": "Pricing", "blockId": "cta"}]
    assert w.a.get(f"/sites/{w.sid()}/automations?actionId=nope").json()["total"] == 0
    assert len(w.a.get(f"/sites/{w.sid()}/actions/{aid}/usage").json()["items"]) == 1


def test_a_browser_form_posts_without_a_script_303_back_to_the_page_with_a_short_cookie_a_success_page_redirects_there(w):
    created = w.made(name="Plain")
    res = w.press(created["action"]["id"], {"_page": "/pricing"}, {"Accept": "text/html"})
    # the page is not live yet: the visitor goes back to the site's root, never to a path made up
    assert res.status_code == 303 and res.headers["location"] == "/shop"
    assert re.search(r"qs_action=ok:Done\.", res.headers["set-cookie"]) and "Path=/shop" in res.headers["set-cookie"] and "Max-Age=30" in res.headers["set-cookie"]
    publish(w.a, w.sid(), [w.site["homePageId"], w.page["id"]])
    assert w.press(created["action"]["id"], {"_page": "/pricing"}, {"Accept": "text/html"}).headers["location"] == "/shop/pricing"
    done = w.a.put(f"/sites/{w.sid()}/actions/{created['action']['id']}", {**created["action"], "success": {"pageId": w.site["homePageId"]}})
    assert done.status_code == 200
    assert w.press(created["action"]["id"], {"_page": "/pricing"}, {"Accept": "text/html"}).headers["location"] == "/shop"
    # a refusal travels the same way, as a failure message
    refused = w.press(created["action"]["id"], {}, {"Accept": "text/html", "Origin": "https://evil.example.org"})
    assert refused.status_code == 303 and "qs_action=fail:That%20did%20not%20work." in refused.headers["set-cookie"]
    # the cookie is Secure on https
    secure = w.client.post(w.action_url(created["action"]["id"]), data={}, headers={"Origin": f"https://{HOST}", "Accept": "text/html"}, follow_redirects=False)
    assert "Secure" not in secure.headers["set-cookie"]


def test_a_site_in_maintenance_answers_503_with_retry_after_to_public_form_posts_and_action_presses_nothing_stored_no_flow_started_after_it_they_work_again(w):
    created = w.made()
    form = w.a.post(f"/sites/{w.sid()}/forms", {"name": "Guestbook", "fields": [{"name": "who", "label": "Who", "type": "text", "required": True}]}).json()
    assert w.a.post(f"/sites/{w.sid()}/maintenance", {"on": True, "message": "Back soon"}).status_code == 200

    def post(accept):
        return w.client.post(f"/api/qd/site/public/forms/{form['id']}", data={"who": "Ada"}, headers={"Accept": accept}, follow_redirects=False)

    for accept in ("application/json", "text/html"):
        res = post(accept)
        assert (res.status_code, res.headers.get("retry-after"), res.json()["code"]) == (503, "300", "maintenance"), accept
    pressed = w.press(created["action"]["id"])
    assert (pressed.status_code, pressed.headers.get("retry-after"), pressed.json()["code"]) == (503, "300", "maintenance")
    html = w.press(created["action"]["id"], headers={"Accept": "text/html"})
    assert html.status_code == 503 and html.headers.get("retry-after") == "300"
    assert w.a.get(f"/forms/{form['id']}/submissions").json()["total"] == 0
    assert w.runs_of(created["flow"]["id"]) == []
    # its own Retry-After
    assert w.a.post(f"/sites/{w.sid()}/maintenance", {"on": True, "message": "Back soon", "retryAfter": 120}).status_code == 200
    assert w.press(created["action"]["id"]).headers["retry-after"] == "120"
    assert w.a.post(f"/sites/{w.sid()}/maintenance", {"on": False}).status_code == 200
    assert post("application/json").status_code < 400
    assert w.press(created["action"]["id"]).json()["ok"] is True


def test_refusals_another_origin_a_filled_honeypot_told_it_worked_nothing_starts_too_fast_bad_fields_the_limits_per_visitor_the_last_refusal_is_counted(w):
    created = w.made()
    aid = created["action"]["id"]
    saved = w.a.put(f"/sites/{w.sid()}/actions/{aid}", {**created["action"], "fields": [{"name": "n", "type": "number", "maxLength": 5}, {"name": "t", "type": "text", "maxLength": 3}], "limit": {"perVisitor": 2}})
    assert saved.status_code == 200, saved.text
    body = w.press(aid, {}, {"Origin": "https://evil.example.org"}).json()
    assert body["ok"] is False and body["code"] == "refused"
    assert w.press(aid, {}, {"Origin": ""}).status_code == 403
    assert w.press(aid, {"website": "http://spam"}).json()["ok"] is True
    assert w.press(aid, {"_t": "50"}).json()["code"] == "refused"
    assert w.press(aid, {"n": "abc"}).json()["code"] == "refused"
    assert w.press(aid, {"t": "toolong"}).json()["code"] == "refused"
    assert w.press(aid, {"n": "1"}).status_code == 200
    assert w.press(aid, {"n": "2"}).status_code == 200
    limited = w.press(aid, {})
    assert (limited.status_code, limited.json()["code"]) == (429, "refused")
    stats = w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]
    assert stats["total"] == 2 and stats["lastRefused"]["reason"] == "limit_visitor"
    # nothing but the two real presses started a run
    w.until(lambda: len(w.runs_of(created["flow"]["id"])) >= 2)
    assert len(w.runs_of(created["flow"]["id"])) == 2
    # unknown and switched-off actions are 404
    assert w.press("nope").status_code == 404
    assert w.a.put(f"/sites/{w.sid()}/actions/{aid}/enabled", {"enabled": False}).json()["enabled"] is False
    assert w.press(aid).status_code == 404
    # another site's address does not find it either
    assert w.press(aid, site_id="01ARZ3NDEKTSV4RRFFQ69G5FAV").status_code == 404


def test_a_flow_that_is_gone_or_off_answers_the_failure_message_and_counts_as_failed(w):
    created = w.made(failure="Call us instead")
    assert w.client.post(f"{FLOWS}/{created['flow']['id']}/disable").status_code == 200
    off = w.press(created["action"]["id"])
    assert (off.status_code, off.json()) == (503, {"ok": False, "message": "Call us instead", "redirect": None, "code": "refused"})
    assert w.a.get(f"/sites/{w.sid()}/actions/{created['action']['id']}").json()["flow"]["state"] == "off"


def test_actions_are_checked_the_engines_validation_an_unknown_flow_the_permission_to_name_one_delete_is_refused_while_a_button_uses_it(w):
    bad = w.a.post(f"/sites/{w.sid()}/actions", {"name": "", "enabled": True, "flowId": None})
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_action")
    ghost = w.a.post(f"/sites/{w.sid()}/actions", {"name": "Ghost", "enabled": True, "flowId": "no-such-flow"})
    assert (ghost.status_code, ghost.json()["code"]) == (400, "unknown_flow")
    unbound = w.a.post(f"/sites/{w.sid()}/actions", {"name": "Later", "enabled": True})
    assert unbound.status_code == 201
    assert w.a.put(f"/sites/{w.sid()}/actions/made-up", {"name": "Made up", "enabled": True}).status_code == 404
    assert re.match(r"^act-", unbound.json()["id"]) and unbound.json()["flowId"] is None and unbound.json()["flow"]["state"] == "unbound"
    created = w.made()
    w.set_blocks([{"id": "cta", "type": "hero", "settings": {"title": "T", "primaryLabel": "Go", "primaryLink": {"type": "action", "actionId": created["action"]["id"]}}}])
    used = w.a.delete(f"/sites/{w.sid()}/actions/{created['action']['id']}")
    assert (used.status_code, used.json()["code"]) == (409, "in_use")
    w.set_blocks([])
    assert w.a.delete(f"/sites/{w.sid()}/actions/{created['action']['id']}?flow=1").status_code == 204
    assert w.client.get(f"{FLOWS}/{created['flow']['id']}").status_code == 404
    assert w.a.get(f"/sites/{w.sid()}/actions").json()["total"] == 1
    # a document may link only to an action of its site
    page = w.a.get(f"/pages/{w.page['id']}").json()
    res = w.a.put(f"/pages/{w.page['id']}", {"revision": page["revision"], "document": {"version": 1, "blocks": [{"id": "cta", "type": "hero", "settings": {"title": "T", "primaryLabel": "Go", "primaryLink": {"type": "action", "actionId": "act-nope"}}}]}})
    assert res.status_code == 400 and any(e["code"] == "unknown_action" for e in res.json()["errors"])


def test_a_test_run_marks_test_true_is_not_counted_and_ignores_the_limits_the_recipe_form_edits_the_flow_until_it_is_changed_elsewhere(w):
    created = w.made()
    test = w.a.post(f"/sites/{w.sid()}/actions/{created['action']['id']}/test")
    assert (test.status_code, test.json()["status"]) == (200, "queued")
    run = w.until(lambda: (lambda r: r if r["status"] == "completed" else None)(w.run(test.json()["runId"])))
    assert run["input"]["test"] is True and run["input"]["actionId"] == created["action"]["id"]
    assert w.a.get(f"/sites/{w.sid()}/actions/{created['action']['id']}").json()["stats"]["total"] == 0
    # the recipe form
    edited = w.a.put(f"/sites/{w.sid()}/actions/{created['action']['id']}/recipe", {"params": {"message": "New text"}})
    assert edited.status_code == 200, edited.text
    flow = w.flow(created["flow"]["id"])
    assert flow["recipe"]["params"] == {"message": "New text"} and "New text" in str(flow["definition"])
    # changed in the flow editor: the marker goes
    w.client.put(f"{FLOWS}/{created['flow']['id']}", json={"definition": {**flow["definition"], "variables": {"x": 1}}, "expectedRevision": flow["draftRevision"]})
    detached = w.a.put(f"/sites/{w.sid()}/actions/{created['action']['id']}/recipe", {"params": {"message": "Again"}})
    assert (detached.status_code, detached.json()["code"]) == (409, "recipe_detached")
    assert w.a.get(f"/sites/{w.sid()}/automations").json()["items"][0]["editable"] == "flow"
    # an action without a flow cannot be tested
    unbound = w.a.post(f"/sites/{w.sid()}/actions", {"name": "Later", "enabled": True}).json()
    assert w.a.post(f"/sites/{w.sid()}/actions/{unbound['id']}/test").json()["code"] == "unbound"


def test_a_form_recipe_makes_a_flow_only_its_test_run_takes_sample_values_the_flow_is_removed_through_the_site(w):
    form = w.a.post(f"/sites/{w.sid()}/forms", {"name": "Contact", "fields": [{"name": "email", "label": "Email", "type": "email", "required": True}]}).json()
    made = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "notify-me", "params": {}, "target": {"kind": "form", "formId": form["id"]}})
    assert made.status_code == 201 and list(made.json()) == ["flow"]
    autos = w.a.get(f"/sites/{w.sid()}/automations?formId={form['id']}").json()
    assert len(autos["items"]) == 1
    row = autos["items"][0]
    assert row["kind"] == "form" and row["when"]["kind"] == "form" and row["when"]["formId"] == form["id"] and row["when"]["formName"] == "Contact" and row["editable"] == "recipe"
    test = w.a.post(f"/sites/{w.sid()}/forms/{form['id']}/flows/{made.json()['flow']['id']}/test", {"values": {"email": "a@b.co"}})
    assert test.status_code == 200, test.text
    run = w.until(lambda: (lambda r: r if r["status"] == "completed" else None)(w.run(test.json()["runId"])))
    assert run["input"]["test"] is True and run["input"]["formId"] == form["id"] and run["input"]["data"]["email"] == "a@b.co"
    assert w.a.delete(f"/sites/{w.sid()}/automations/flow:{made.json()['flow']['id']}").status_code == 204
    assert w.a.get(f"/sites/{w.sid()}/automations").json()["total"] == 0


def test_the_page_of_a_press_comes_from_the_referer_when_the_form_has_no_page_the_event_carries_page_id_page_path_and_page_title(w):
    made = w.made()
    w.set_blocks([{"id": "cta", "type": "hero", "settings": {"title": "T", "primaryLabel": "Go", "primaryLink": {"type": "action", "actionId": made["action"]["id"]}}}])
    publish(w.a, w.sid(), [w.site["homePageId"], w.page["id"]])
    res = w.press(made["action"]["id"], {"_t": "4000"}, {"Referer": f"https://{HOST}/shop/pricing"})
    assert res.status_code == 200
    run = w.completed_run(made["flow"]["id"])
    data = w.run(run["id"])["trigger"]["data"]
    assert data["pageId"] == w.page["id"] and data["pagePath"] == "/pricing" and data["pageTitle"] == "Pricing"
    # a page the site does not have, or another site's path, is left out
    assert w.press(made["action"]["id"], {"_t": "4000"}, {"Origin": "", "Referer": f"https://{HOST}/elsewhere/x"}).status_code == 200
    runs = w.until(lambda: w.runs_of(made["flow"]["id"]) if len(w.runs_of(made["flow"]["id"])) >= 2 else None)
    paths = sorted(w.until(lambda r=r: w.run(r["id"])["trigger"]["data"])["pagePath"] for r in runs)
    assert paths == ["", "/pricing"]


def test_a_press_with_the_referer_of_a_forged_or_broken_address_never_fails(w):
    made = w.made()
    for referer in ("https://shop.example.com/%zz", "not a url", "https://shop.example.com/shop/../../x", "https://shop.example.com/shop/%E0%A4%A", "//evil/x"):
        assert w.press(made["action"]["id"], {"_t": "4000"}, {"Origin": "", "Referer": referer}).status_code in (200, 403), referer


def test_the_recipe_of_an_event_flow_or_a_form_flow_is_edited_through_the_automation_409_recipe_detached_once_changed_elsewhere_404_for_a_flow_of_another_kind(w):
    form = w.a.post(f"/sites/{w.sid()}/forms", {"name": "Contact", "fields": [{"name": "email", "label": "Email", "type": "email", "required": True}]}).json()
    ev = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "entry-approved", "params": {"do": "notify-me", "message": "one"},
                                                              "target": {"kind": "event", "event": "site:submission-status-changed", "formId": form["id"]}}).json()
    fm = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "notify-me", "params": {"message": "form one"}, "target": {"kind": "form", "formId": form["id"]}}).json()

    def edit(flow_id, params):
        return w.a.put(f"/sites/{w.sid()}/automations/flow:{flow_id}/recipe", {"params": params})

    a = edit(ev["flow"]["id"], {"do": "notify-me", "message": "two"})
    assert (a.status_code, a.json()["recipe"]) == (200, {"id": "entry-approved", "params": {"do": "notify-me", "message": "two"}})
    assert "two" in str(w.flow(ev["flow"]["id"])["definition"]) and form["id"] in w.flow(ev["flow"]["id"])["trigger"]["filter"]
    b = edit(fm["flow"]["id"], {"message": "form two"})
    assert (b.status_code, w.flow(fm["flow"]["id"])["recipe"]["params"]) == (200, {"message": "form two"})
    assert edit(ev["flow"]["id"], {"do": "bogus"}).json()["code"] == "invalid_params"
    f = w.flow(ev["flow"]["id"])
    w.client.put(f"{FLOWS}/{ev['flow']['id']}", json={"definition": {**f["definition"], "variables": {"x": 1}}, "expectedRevision": f["draftRevision"]})
    detached = edit(ev["flow"]["id"], {"do": "notify-me", "message": "three"})
    assert (detached.status_code, detached.json()["code"]) == (409, "recipe_detached")
    assert w.a.put(f"/sites/{w.sid()}/automations/flow:nope/recipe", {"params": {}}).status_code == 404
    assert w.a.put(f"/sites/{w.sid()}/automations/other:{ev['flow']['id']}/recipe", {"params": {}}).status_code == 404


def test_commands_recipes_add_from_a_recipe_list_set_disable_stats_test_remove(w):
    from .command_helpers import run_command

    def run(line):
        return run_command(w.client, w.h.cli, line)

    recipes = run("site actions recipes")
    assert re.search(r"notify-me[\s\S]*add-row", recipes.plain)
    added = run(f'site actions add {w.sid()} recipe=notify-me page={w.page["id"]} name="Call me" message="Thanks"')
    assert added.exit_code == 0 and re.search(r'Action "Call me" \(act-[0-9a-f]{12}\) made', added.plain), added.plain
    cm = w.a.get(f"/sites/{w.sid()}/actions").json()["items"][0]["id"]
    assert re.search(r"act-[0-9a-f]{12}[\s\S]*Call me", run(f"site actions list {w.sid()}").plain)
    assert run(f'site actions set {w.sid()} {cm} per-visitor=3 failure="Try later"').exit_code == 0
    one = w.a.get(f"/sites/{w.sid()}/actions/{cm}").json()
    assert one["limit"] == {"perVisitor": 3} and one["failure"] == "Try later" and one["success"] == {"message": "Thanks"}
    assert run(f'site actions set {w.sid()} {cm} param-message="Hello"').exit_code == 0
    assert w.a.get(f"/sites/{w.sid()}/automations").json()["items"][0]["recipe"]["params"] == {"message": "Hello"}
    assert run(f"site actions disable {w.sid()} {cm}").exit_code == 0
    assert w.a.get(f"/sites/{w.sid()}/actions/{cm}").json()["enabled"] is False
    assert re.search(r"Pressed 0 time", run(f"site actions stats {w.sid()} {cm}").plain)
    assert re.search(r"Test run .* started", run(f"site actions test {w.sid()} {cm}").plain)
    assert "Would remove" in run(f"site actions remove {w.sid()} {cm} flow=1").plain
    # by name
    assert run(f'site actions remove {w.sid()} "Call me" flow=1 --yes').exit_code == 0
    assert w.a.get(f"/sites/{w.sid()}/actions").json()["total"] == 0


def test_event_recipes_three_are_offered_one_makes_a_flow_only_filtered_to_the_event_of_the_site_the_effect_decides_what_else_it_needs_they_are_listed_as_events(w):
    items = w.a.get("/action-recipes").json()["items"]
    assert [r["id"] for r in items if "event" in r["for"]] == ["entry-approved", "page-not-found", "publish-failed"]
    assert [f["name"] for f in next(r for r in items if r["id"] == "entry-approved")["fields"]] == ["do", "to", "subject", "message", "project", "title"]
    form = w.a.post(f"/sites/{w.sid()}/forms", {"name": "Guestbook", "fields": [{"name": "who", "label": "Who", "type": "text", "required": True}]}).json()
    made = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "entry-approved", "params": {"do": "notify-me", "message": "An entry is live"},
                                                                "target": {"kind": "event", "event": "site:submission-status-changed", "formId": form["id"]}})
    assert made.status_code == 201 and list(made.json()) == ["flow"]
    flow = w.flow(made.json()["flow"]["id"])
    assert flow["enabled"] is True and flow["recipe"]["recipe"] == "entry-approved" and flow["recipe"]["params"] == {"do": "notify-me", "message": "An entry is live"}
    assert flow["trigger"]["event"] == "site:submission-status-changed" and "data.status == 'approved'" in flow["trigger"]["filter"] and form["id"] in flow["trigger"]["filter"]
    # it runs when an entry is approved
    assert w.client.post(f"/api/qd/site/public/forms/{form['id']}", data={"who": "Ada"}, headers={"Accept": "application/json"}).status_code < 400
    entry = w.a.get(f"/forms/{form['id']}/submissions").json()["items"][0]
    assert w.client.patch(f"/api/v1/qd/site/submissions/{entry['id']}", json={"status": "approved"}).status_code == 200
    assert w.completed_run(made.json()["flow"]["id"])
    assert w.notified[-1]["message"] == "An entry is live"
    autos = w.a.get(f"/sites/{w.sid()}/automations?kind=event").json()["items"]
    assert len(autos) == 1 and autos[0]["kind"] == "event" and autos[0]["editable"] == "recipe"
    assert autos[0]["when"]["label"] == "An entry is approved" and autos[0]["when"]["event"] == "site:submission-status-changed" and autos[0]["when"]["formId"] == form["id"]
    assert autos[0]["then"] == {"text": "notify me in the Console"}
    # page-not-found with no form; a wrong event, a form where it makes no sense, an unmet effect
    url = f"/sites/{w.sid()}/actions/from-recipe"
    assert w.a.post(url, {"recipe": "page-not-found", "params": {"do": "notify-me"}, "target": {"kind": "event", "event": "site:page-not-found"}}).status_code == 201
    assert w.a.post(url, {"recipe": "page-not-found", "params": {"do": "notify-me"}, "target": {"kind": "event", "event": "site:published"}}).json()["code"] == "invalid_target"
    assert w.a.post(url, {"recipe": "publish-failed", "params": {"do": "notify-me"}, "target": {"kind": "event", "event": "site:publish-failed", "formId": form["id"]}}).json()["code"] == "invalid_target"
    bad = w.a.post(url, {"recipe": "publish-failed", "params": {"do": "email-me"}, "target": {"kind": "event", "event": "site:publish-failed"}})
    # without a messaging plugin the effect email-me is not available: the effect's needs count (409); the missing address would be 400 invalid_params
    assert (bad.status_code, bad.json()["code"]) == (409, "recipe_needs")


def test_sentences_and_labels_are_plain_no_braces_events_and_schedules_in_words_runs_of_the_last_7_days_counted_for_event_rows(w):
    made = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "create-task", "params": {"project": "DEMO", "title": "Call back a visitor of {{ trigger.data.pagePath }}"},
                                                                "target": {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}, "name": "Call me"})
    assert made.status_code == 201, made.text

    def schedule(cron):
        d = w.event_definition("site:page-published", "")
        d["nodes"][0] = {"id": "trigger", "type": "trigger.schedule", "config": {"cron": cron}}
        return d

    w.system_flow("own-monday", schedule("0 3 * * 1"))
    w.system_flow("own-published", w.event_definition("site:page-published", f"data.siteId == '{w.sid()}'"))
    w.system_flow("own-pressed", w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}'"))
    rows = w.a.get(f"/sites/{w.sid()}/automations").json()["items"]

    def when(name):
        return next(r for r in rows if r["flow"]["name"] == name)["when"]

    assert when("own-monday")["kind"] == "schedule" and when("own-monday")["label"] == "Every Monday at 03:00" and when("own-monday")["schedule"] == "0 3 * * 1"
    assert when("own-published")["kind"] == "event" and when("own-published")["label"] == "A page is published" and when("own-published")["event"] == "site:page-published"
    assert when("own-pressed")["label"] == "A button is pressed"
    assert "{{" not in str([[r["when"], r["then"], r["flow"]["title"]] for r in rows])
    assert next(r for r in rows if r["kind"] == "action")["then"]["text"] == 'create a task "Call back a visitor of the page" in DEMO'
    # a run of an event flow in the last 7 days is counted
    flow_id = next(r for r in rows if r["flow"]["name"] == "own-monday")["flow"]["id"]
    w.call(lambda: w.flows.service.start_run(flow_id, {}))
    after = next(r for r in w.a.get(f"/sites/{w.sid()}/automations").json()["items"] if r["flow"]["name"] == "own-monday")
    assert after["stats"]["last7Days"] == 1


def test_a_create_task_recipe_adds_its_flow_to_the_projects_members_itself_a_person_who_may_not_manage_the_project_is_told_who_can_deleting_the_flow_takes_the_membership_away(w):
    target = {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}
    url = f"/sites/{w.sid()}/actions/from-recipe"
    made = w.a.post(url, {"recipe": "create-task", "params": {"project": "DEMO", "title": "Follow up"}, "target": target, "name": "Task me"})
    assert made.status_code == 201, made.text
    flow_id, action_id = made.json()["flow"]["id"], made.json()["action"]["id"]
    assert any(m["kind"] == "flow" and m["subjectId"] == flow_id for m in w.members("DEMO"))
    # an event recipe whose effect is create-task does the same
    ev = w.a.post(url, {"recipe": "publish-failed", "params": {"do": "create-task", "project": "DEMO", "title": "Fix publishing"}, "target": {"kind": "event", "event": "site:publish-failed"}})
    assert ev.status_code == 201, ev.text
    assert len([m for m in w.members("DEMO") if m["kind"] == "flow"]) == 2
    # unknown project
    nope = w.a.post(url, {"recipe": "create-task", "params": {"project": "NOPE", "title": "x"}, "target": target, "name": "Nope"})
    assert (nope.status_code, nope.json()["code"]) == (400, "invalid_params")

    # a person who may not manage the members: refused with the need, and nothing is left behind
    class Refusing:
        async def get_members(self, *_a):
            return {"items": []}

        async def set_members(self, *_a):
            raise type("Forbidden", (Exception,), {"status": 403})("forbidden")

    real = w.service.options.tasks
    before = w.client.get(f"{FLOWS}?scope=site:{w.sid()}&size=50").json()["total"]
    w.service.options.tasks = lambda: Refusing()
    try:
        refused = w.a.post(url, {"recipe": "create-task", "params": {"project": "DEMO", "title": "y"}, "target": target, "name": "Refused"})
        assert (refused.status_code, refused.json()["code"], refused.json()["needs"][0]["plugin"]) == (409, "recipe_needs", "tasks")
        assert w.client.get(f"{FLOWS}?scope=site:{w.sid()}&size=50").json()["total"] == before
    finally:
        w.service.options.tasks = real
    # removing the recipe-made flow removes the membership
    assert w.a.delete(f"/sites/{w.sid()}/actions/{action_id}?flow=1").status_code == 204
    assert w.until(lambda: len([m for m in w.members("DEMO") if m["kind"] == "flow"]) == 1)
    assert not any(m["subjectId"] == flow_id for m in w.members("DEMO"))


def test_a_recipe_moved_to_another_project_leaves_the_old_one(w):
    from qodalis_server_tasks import SYSTEM_CALLER as TASKS

    w.call(lambda: w.tasks.service.create_project(TASKS, {"key": "OTHER", "name": "Other"}))
    w.make_admin("OTHER")
    made = w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": "create-task", "params": {"project": "DEMO", "title": "T"},
                                                                "target": {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}, "name": "Move me"}).json()
    flow_id = made["flow"]["id"]
    assert any(m["subjectId"] == flow_id for m in w.members("DEMO"))
    moved = w.a.put(f"/sites/{w.sid()}/automations/action:{made['action']['id']}/recipe", {"params": {"project": "OTHER", "title": "T"}})
    assert moved.status_code == 200, moved.text
    assert any(m["subjectId"] == flow_id for m in w.members("OTHER"))
    assert not any(m["subjectId"] == flow_id for m in w.members("DEMO"))


def test_refused_presses_are_not_stored_a_storm_of_them_moves_one_counter_row_answers_one_generic_body_and_the_lists_stay_as_cheap_as_before(w):
    made = w.made()
    aid = made["action"]["id"]
    bodies = set()
    for i in range(300):
        res = w.press(aid, {}, {"Origin": "https://evil.example.org" if i % 2 else ""})
        bodies.add(res.text)
    assert len(bodies) == 1 and res.json() == {"ok": False, "message": "That did not work. Please try again later.", "redirect": None, "code": "refused"}
    stats = w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]
    assert stats["total"] == 0 and stats["last7Days"] == 0 and stats["refused"] == 300 and stats["lastRefused"]["reason"] == "origin"
    store = w.h.plugin.store
    if hasattr(store, "connection"):
        async def count(table):
            async def read(db):
                return (await db.query(f"SELECT COUNT(*) AS n FROM {quote_table(db.dialect, store.names[table], None)}"))[0]["n"]

            async with store.connection.session() as db:
                return await read(db)

        assert w.call(lambda: count("SiteActionPresses")) == 0 and w.call(lambda: count("SiteActionCounters")) <= 1
    else:
        assert store._presses == [] and len(store._counters) <= 1
    # accepted presses are rows and counted; a refusal after them does not hide them
    assert w.press(aid, {"_t": "5000"}).status_code == 200
    again = w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]
    assert again["total"] == 1 and again["last7Days"] == 1 and again["refused"] == 300


def test_what_decides_where_something_goes_is_a_literal_no_placeholder_in_to_url_flow_or_project_the_url_passes_the_allowed_hosts_subject_and_title_are_one_line_limits_are_capped(w):
    target = {"kind": "button", "pageId": w.page["id"], "blockId": "b", "field": "primaryLink"}
    n = [0]

    def make(recipe, params):
        n[0] += 1
        return w.a.post(f"/sites/{w.sid()}/actions/from-recipe", {"recipe": recipe, "params": params, "target": target, "name": f"T {n[0]}"})

    def field(res):
        body = res.json()
        return [res.status_code, body.get("code"), (body.get("errors") or [{}])[0].get("field")]

    assert field(make("call-url", {"url": "{{ trigger.data.fields.u }}"})) == [400, "invalid_params", "url"]
    assert field(make("call-url", {"url": "http://insecure.example.com/x"})) == [400, "invalid_params", "url"]
    assert field(make("run-flow", {"flow": "{{ trigger.data.fields.f }}"})) == [400, "invalid_params", "flow"]
    assert field(make("run-flow", {"flow": "no-such-flow"})) == [400, "invalid_params", "flow"]
    assert field(make("create-task", {"project": "{{ x }}", "title": "T"})) == [400, "invalid_params", "project"]
    # the url passes the allowed hosts of the flows plugin
    original = w.flows.service.settings
    w.flows.service.settings = {"httpAllowedHosts": ["api.example.com"]}
    try:
        assert field(make("call-url", {"url": "https://other.example.org/x"})) == [400, "invalid_params", "url"]
        assert make("call-url", {"url": "https://api.example.com/x"}).status_code == 201
    finally:
        w.flows.service.settings = original
    # a limit above the cap
    made = w.made()
    raised = w.a.put(f"/sites/{w.sid()}/actions/{made['action']['id']}", {**made["action"], "limit": {"perVisitor": 5000}})
    assert (raised.status_code, raised.json()["code"]) == (400, "invalid_action")


def test_the_recipe_marker_cannot_be_set_through_the_flows_http_api_a_forged_one_is_dropped_and_the_site_does_not_offer_to_edit_or_remove_such_a_flow(w):
    definition = w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}'", permissions=["site:edit"])
    forged = w.client.post(FLOWS, json={"name": "forged", "definition": definition, "recipe": {"recipe": "email-me", "params": {"to": "owner@example.com"}}}).json()
    assert forged["name"] == "forged" and "recipe" not in forged
    assert "recipe" not in w.client.get(f"{FLOWS}/{forged['id']}").json()
    made = w.made()
    flow = w.flow(made["flow"]["id"])
    changed = w.client.put(f"{FLOWS}/{made['flow']['id']}", json={"definition": {**flow["definition"], "variables": {"x": 1}}, "expectedRevision": flow["draftRevision"], "recipe": flow["recipe"]}).json()
    assert "recipe" not in changed
    assert w.a.delete(f"/sites/{w.sid()}/automations/flow:{forged['id']}").status_code == 409


def test_removing_an_action_refused_with_403_before_anything_changes_when_the_person_may_not_remove_its_flow_otherwise_its_recipe_made_flow_goes_too_and_any_other_flow_that_filters_on_it_is_switched_off_the_id_is_never_given_again(w):
    made = w.made()
    aid = made["action"]["id"]
    own = w.system_flow("mine-on-button", w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}' && data.actionId == '{aid}'", permissions=["site:edit"]))
    unrelated = w.system_flow("unrelated", w.event_definition("site:action-pressed", f"data.siteId == '{w.sid()}' && data.actionId == 'some-other'", permissions=["site:edit"]))
    refused = None
    try:
        w.call(lambda: w.service.actions.remove(w.sid(), aid, {}, caller(lambda p: p != "flows:edit")))
    except Exception as err:  # noqa: BLE001
        refused = err
    assert refused is not None and getattr(refused, "status", None) == 403
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").status_code == 200
    assert w.client.get(f"{FLOWS}/{made['flow']['id']}").status_code == 200
    assert w.a.delete(f"/sites/{w.sid()}/actions/{aid}").status_code == 204
    assert w.client.get(f"{FLOWS}/{made['flow']['id']}").status_code == 404
    assert w.client.get(f"{FLOWS}/{own['id']}").json()["enabled"] is False
    assert w.client.get(f"{FLOWS}/{unrelated['id']}").json()["enabled"] is True
    # the same name again is a new id
    assert w.made()["action"]["id"] != aid


def test_the_last_error_of_a_flow_is_shown_only_to_someone_who_may_read_flows(w):
    definition = w.event_definition("site:page-published", f"data.siteId == '{w.sid()}'", steps=[{"id": "boom", "type": "control.fail", "config": {"message": "secret provider answer"}}], permissions=["site:read"])
    definition["nodes"] = definition["nodes"][:-1]
    definition["edges"] = definition["edges"][:-1]
    flow = w.system_flow("fails", definition)

    async def fail():
        from qodalis_server_flows import SYSTEM_CALLER

        started = await w.flows.service.start_run(flow["id"], {}, SYSTEM_CALLER)
        await w.flows.service.wait_for_run(SYSTEM_CALLER, started["runId"], 10_000, poll_ms=10)

    w.call(fail)

    def row(result):
        return next(r for r in result["items"] if r["flow"]["name"] == "fails")

    seen = row(w.call(lambda: w.service.actions.automations(w.sid(), {}, caller())))
    assert seen["stats"]["lastRun"]["status"] == "failed" and "secret provider answer" in str(seen["stats"]["lastRun"]["error"])
    hidden = row(w.call(lambda: w.service.actions.automations(w.sid(), {}, caller(lambda p: p == "site:read"))))
    assert hidden["stats"]["lastRun"]["status"] == "failed" and hidden["stats"]["lastRun"]["error"] is None
