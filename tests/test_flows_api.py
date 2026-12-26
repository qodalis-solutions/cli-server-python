"""The flows API (``/api/v1/qcli/flows``) through ``create_cli_server``: every route once for success and once for its permission, errors,
ETag, events, shutdown (ported from the Node reference ``flows-api.test.ts``)."""

from __future__ import annotations

import time

from .flows_api_helpers import ALL, BOOM, F, HELLO, V1, rig


def test_create_edit_validate_publish_run_versions_duplicate_enable_disable_delete_every_route_works() -> None:
    with rig() as r:
        created = r.api("post", "", body={"name": "hello", "title": "Hello", "definition": HELLO})
        assert created.status_code == 201
        assert created.json() | {} and created.json()["name"] == "hello" and created.json()["title"] == "Hello"
        assert created.json()["publishedVersion"] is None and created.json()["enabled"] is False
        id_ = created.json()["id"]
        assert r.api("get", "/hello").json()["id"] == id_
        listed = r.api("get", "").json()
        assert listed["total"] == 1 and listed["items"][0]["name"] == "hello" and listed["items"][0]["trigger"]["type"] == "trigger.manual"
        saved = r.api("put", f"/{id_}", body={"title": "Hi", "expectedRevision": created.json()["draftRevision"]})
        assert saved.status_code == 200 and saved.json()["title"] == "Hi"
        assert r.api("post", f"/{id_}/validate", body={}).json()["valid"] is True
        published = r.api("post", f"/{id_}/publish", body={"note": "first"})
        assert published.json()["version"] == 1
        assert r.api("get", f"/{id_}/versions").json()["total"] == 1
        assert r.api("get", f"/{id_}/versions/1").json()["version"] == 1
        assert r.api("post", f"/{id_}/versions/1/restore").status_code == 200

        started = r.api("post", f"/{id_}/run", body={"input": {"name": "Ana"}})
        assert started.status_code == 202
        run = r.finished(started.json()["runId"])
        assert run["status"] == "completed" and run["output"] == {"greeting": "Hello, Ana!"}
        assert r.api("get", "/runs").json()["total"] >= 1
        assert len(r.api("get", f"/runs/{run['id']}/steps").json()["items"]) > 0

        assert r.api("post", f"/{id_}/duplicate", body={"name": "hello-copy"}).status_code == 201
        assert r.api("post", f"/{id_}/enable").json()["enabled"] is True
        assert r.api("post", f"/{id_}/disable").json()["enabled"] is False
        retried = r.api("post", f"/runs/{run['id']}/retry")
        assert retried.status_code == 400 and retried.json()["error"] == "not_retryable"  # a completed run is not retryable
        assert r.api("post", f"/runs/{run['id']}/cancel").json()["error"] == "not_cancellable"
        assert r.api("delete", f"/{id_}").status_code == 204
        assert r.api("get", f"/{id_}").status_code == 404


def test_get_stats_the_answer_400_for_a_bad_range_and_the_route_is_not_taken_for_a_flow_id() -> None:
    with rig({"reader": ["flows:read"], "nobody": []}) as r:
        id_ = r.api("post", "", "root", {"name": "f", "definition": HELLO}).json()["id"]
        r.api("post", f"/{id_}/publish", "root", {})
        r.finished(r.api("post", f"/{id_}/run", "root", {"input": {"name": "Ana"}}).json()["runId"], "root")
        stats = r.api("get", "/stats", "reader")
        assert stats.status_code == 200
        body = stats.json()
        assert body["range"] == "24h" and body["bucketSeconds"] == 3600 and body["flows"] == {"total": 1, "enabled": 0}
        assert body["runs"]["total"] == 1 and body["runs"]["completed"] == 1 and body["runs"]["active"] == 0 and body["durationMs"]["sample"] == 1
        assert len(body["buckets"]) == 24
        assert [(t["flowId"], t["flowName"], t["runs"], t["failed"]) for t in body["topFlows"]] == [(id_, "f", 1, 0)]
        assert r.api("get", "/stats?range=1h", "reader").json()["bucketSeconds"] == 60
        assert len(r.api("get", "/stats?range=7d", "reader").json()["buckets"]) == 168
        bad = r.api("get", "/stats?range=2h", "reader")
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_field" and bad.json()["field"] == "range"
        assert r.api("get", "/stats?range=a&range=b", "reader").status_code == 400
        assert r.api("get", "/stats?range=1h&range=24h", "reader").status_code == 400  # a repeated parameter is no range, even of valid values
        assert r.api("get", "/stats", "nobody").status_code == 403
        assert r.api("get", "/stats?range=2h", "nobody").status_code == 403  # forbidden before invalid
        # the route comes before /{id}: GET /stats is the stats, not the flow named "stats"
        r.api("post", "", "root", {"name": "stats", "definition": HELLO})
        assert "buckets" in r.api("get", "/stats", "reader").json()


def test_every_route_is_refused_without_its_permission() -> None:
    with rig({"reader": ["flows:read"], "runner": ["flows:read", "flows:run"], "nobody": []}) as r:
        made = r.api("post", "", "root", {"name": "f", "definition": HELLO})
        id_ = made.json()["id"]
        r.api("post", f"/{id_}/publish", "root", {})
        run = r.api("post", f"/{id_}/run", "root", {}).json()["runId"]
        denied = [
            ("get", "", "nobody", None), ("get", "/steps", "nobody", None), ("get", f"/{id_}", "nobody", None), ("get", "/runs", "nobody", None),
            ("get", "/stats", "nobody", None),
            ("post", "", "reader", {"name": "g"}), ("put", f"/{id_}", "reader", {"title": "x", "expectedRevision": 1}), ("delete", f"/{id_}", "reader", None),
            ("post", f"/{id_}/duplicate", "reader", {"name": "g"}), ("post", f"/{id_}/publish", "reader", {}), ("post", f"/{id_}/enable", "reader", None),
            ("post", f"/{id_}/disable", "reader", None), ("post", f"/{id_}/versions/1/restore", "reader", None), ("post", f"/{id_}/run", "reader", {}),
            ("post", f"/runs/{run}/cancel", "reader", None), ("post", f"/runs/{run}/retry", "reader", None),
        ]
        for method, path, who, body in denied:
            res = r.api(method, path, who, body)
            assert res.status_code == 403, f"{method} {path} as {who}: {res.status_code}"
        # reading works for a reader
        assert r.api("get", "", "reader").status_code == 200
        assert r.api("get", f"/runs/{run}", "reader").status_code == 200


def test_a_flows_run_only_caller_can_run_a_flow_but_not_edit() -> None:
    with rig({"runner": ["flows:read", "flows:run"]}) as r:
        id_ = r.api("post", "", "root", {"name": "f", "definition": HELLO}).json()["id"]
        r.api("post", f"/{id_}/publish", "root", {})
        run = r.api("post", f"/{id_}/run", "runner", {"input": {"name": "Bo"}})
        assert run.status_code == 202
        assert r.finished(run.json()["runId"], "runner")["status"] == "completed"
        assert r.api("put", f"/{id_}", "runner", {"title": "x", "expectedRevision": 1}).status_code == 403


def test_errors_reach_http_with_their_status_and_body() -> None:
    with rig() as r:
        bad = r.api("post", "", body={"name": "Bad Name!"})
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_field" and bad.json()["field"] == "name" and isinstance(bad.json()["message"], str)
        assert r.api("post", "", body={"name": "steps"}).status_code == 400
        id_ = r.api("post", "", body={"name": "a", "definition": HELLO}).json()["id"]
        assert r.api("post", "", body={"name": "a"}).status_code == 409
        assert r.api("post", "", body={"name": "a"}).json()["error"] == "name_taken"
        assert r.api("get", "/nope").json()["error"] == "not_found"
        assert r.api("put", f"/{id_}", body={"title": "x", "expectedRevision": 99}).status_code == 409
        assert r.api("put", f"/{id_}", body={"title": "x"}).json()["field"] == "expectedRevision"
        broken = r.api("post", "", body={"name": "broken", "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "x", "type": "nope.type", "config": {}}], "edges": []}}).json()
        publish = r.api("post", f"/{broken['id']}/publish")
        assert publish.status_code == 400 and publish.json()["error"] == "invalid_definition" and isinstance(publish.json()["issues"], list)
        assert r.api("post", f"/{id_}/enable").json()["error"] == "not_published"
        assert r.api("post", f"/{id_}/run", body={"version": "x"}).status_code == 400
        assert r.api("get", "?size=0").status_code == 400
        assert r.api("get", "/runs/nope").status_code == 404
        assert r.api("get", f"/{id_}/versions/x").status_code == 404
        invalid = r.client.post(F, content="{bad", headers={"Content-Type": "application/json"})
        assert invalid.status_code == 400 and invalid.json()["error"] == "invalid_json" and invalid.json()["message"] == "the body is not valid JSON"
        too_large = r.client.post(F, content=b'{"name":"' + b"a" * (2 * 1024 * 1024 + 1) + b'"}', headers={"Content-Type": "application/json"})
        assert too_large.status_code == 413 and too_large.json()["error"] == "too_large"
        # a published flow with a run can be deleted
        r.api("post", f"/{id_}/publish")
        run_id = r.api("post", f"/{id_}/run", body={}).json()["runId"]
        r.finished(run_id)
        assert r.api("delete", f"/{id_}").status_code == 204


def test_get_steps_has_an_etag_answers_304_to_if_none_match_and_changes_after_a_step_is_registered() -> None:
    from qodalis_cli_server_abstractions import FlowStepType

    with rig() as r:
        first = r.api("get", "/steps")
        assert first.status_code == 200
        assert "control.if" in [s["type"] for s in first.json()]
        etag = first.headers["etag"]
        assert etag and first.headers["cache-control"] == "private, max-age=0, must-revalidate"
        again = r.client.get(f"{F}/steps", headers={"If-None-Match": etag})
        assert again.status_code == 304
        r.flows.registry.register(FlowStepType(type="demo.echo", title="Echo", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}}), "demo")
        changed = r.client.get(f"{F}/steps", headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.headers["etag"] != etag
        assert "demo.echo" in [s["type"] for s in changed.json()]


def test_it_declares_its_events_and_permissions_in_the_catalog() -> None:
    with rig() as r:
        items = r.client.get(f"{V1}/events/catalog?q=flow:&size=100").json()["items"]
        types = [e for e in items if e["type"].startswith("flow:")]
        assert {"flow:created", "flow:published", "flow:run-completed", "flow:run-failed"} <= {e["type"] for e in types}
        assert all(e["group"] == "Flows" and e["source"] for e in types)
        assert next(e for e in types if e["type"] == "flow:created")["audience"] == {"permission": "flows:read"}
        perms = sorted(p.name for p in r.cli.builder.permissions.all() if p.name.startswith("flows:"))
        assert perms == sorted([*ALL, "flows:tasks", "flows:cache"])


def test_the_console_page_is_registered_with_its_overview_card_and_palette_widgets_and_search(tmp_path) -> None:
    (tmp_path / "extension.js").write_text("export default {};")
    with rig(configure=lambda b: b.set_console_dir(str(tmp_path))) as r:
        extension = next(e for e in r.cli.builder.console_extensions if e.id == "flows")
        assert (extension.group, extension.permission, list(extension.widgets), extension.search) == ("operations", "flows:read", ["overview", "palette"], "/?q=")
        assert extension.titles["es"] == "Flujos" and extension.order == 20 and extension.icon == "🔀"


def test_a_failed_run_publishes_flow_run_failed() -> None:
    with rig() as r:
        seen: list[str] = []
        r.client.portal.call(lambda: r.cli.event_bus.subscribe("flow:*", lambda e: seen.append(e.type)))
        id_ = r.api("post", "", body={"name": "boom", "definition": BOOM}).json()["id"]
        r.api("post", f"/{id_}/publish")
        run = r.finished(r.api("post", f"/{id_}/run", body={}).json()["runId"])
        assert run["status"] == "failed"
        assert {"flow:published", "flow:run-started", "flow:run-failed"} <= set(seen)


def test_a_retried_run_clears_started_at_and_completed_at_and_the_new_execution_sets_them() -> None:
    with rig() as r:
        id_ = r.api("post", "", body={"name": "flaky", "definition": BOOM}).json()["id"]
        r.api("post", f"/{id_}/publish")
        run_id = r.api("post", f"/{id_}/run", body={}).json()["runId"]
        first = r.finished(run_id)
        assert first["status"] == "failed"
        time.sleep(0.03)
        assert r.api("post", f"/runs/{run_id}/retry").status_code == 200
        second = r.finished(run_id)
        assert second["status"] == "failed" and second["createdAt"] == first["createdAt"]
        assert second["startedAt"] > first["startedAt"] and second["completedAt"] >= second["startedAt"]


def test_has_draft_changes_is_on_get_the_list_items_and_the_put_answer_a_title_only_edit_does_not_set_it() -> None:
    with rig() as r:
        created = r.api("post", "", body={"name": "drafty", "definition": HELLO})
        id_ = created.json()["id"]
        assert created.json()["hasDraftChanges"] is True
        r.api("post", f"/{id_}/publish")
        assert r.api("get", f"/{id_}").json()["hasDraftChanges"] is False
        assert r.api("get", "").json()["items"][0]["hasDraftChanges"] is False
        titled = r.api("put", f"/{id_}", body={"title": "New title", "expectedRevision": 1})
        assert titled.json()["hasDraftChanges"] is False
        nodes = [{**n, "config": {"values": {"text": "changed"}}} if n["id"] == "set" else n for n in HELLO["nodes"]]
        edited = r.api("put", f"/{id_}", body={"definition": {**HELLO, "nodes": nodes}, "expectedRevision": titled.json()["draftRevision"]})
        assert edited.json()["hasDraftChanges"] is True
        assert r.api("get", f"/{id_}").json()["hasDraftChanges"] is True
        assert r.api("get", "").json()["items"][0]["hasDraftChanges"] is True


def test_dispose_drains_the_worker_and_stops_the_triggers() -> None:
    with rig() as r:
        id_ = r.api("post", "", body={"name": "a", "definition": HELLO}).json()["id"]
        r.api("post", f"/{id_}/publish")
        r.api("post", f"/{id_}/run", body={})
        r.client.portal.call(r.flows.dispose)
        assert r.flows.worker.running == 0


def test_no_route_answers_without_a_token_on_a_protected_server() -> None:
    with rig({}) as r:
        assert r.client.get(F).status_code == 401
        assert r.client.get(f"{F}/steps").status_code == 401


def test_stats_is_a_reserved_name_for_duplicate_and_import_too_and_get_stats_is_the_overview() -> None:
    with rig() as r:
        r.api("post", "", body={"name": "hello", "definition": HELLO})
        dup = r.api("post", "/hello/duplicate", body={"name": "stats"})
        assert dup.status_code == 400 and "reserved" in dup.json()["message"]
        imported = r.api("post", "/import", body={"yaml": "name: stats\nsteps:\n  - type: control.end\n"})
        assert imported.status_code == 400
        assert "range" in r.api("get", "/stats").json()


def test_runs_flow_with_no_such_flow_is_a_flow_id_the_runs_of_a_deleted_flow_or_an_empty_page() -> None:
    with rig() as r:
        created = r.api("post", "", body={"name": "hello", "definition": HELLO})
        id_ = created.json()["id"]
        r.api("post", "/hello/publish", body={})
        run = r.api("post", "/hello/run", body={})
        r.finished(run.json()["runId"])
        assert r.api("delete", "/hello").status_code < 300
        gone = r.api("get", f"/runs?flow={id_}")
        assert gone.status_code == 200 and gone.json()["items"] == [] and gone.json()["total"] == 0
        none = r.api("get", "/runs?flow=nothing-like-it")
        assert none.status_code == 200 and none.json()["items"] == [] and none.json()["total"] == 0
