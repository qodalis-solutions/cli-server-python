"""The reports plugin behind a sign-in: the permission catalog, what each route needs, the data rights of writers and the data
rights runners do not need (decision D3).  Ported from the Node ``reports-permissions`` tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from qodalis_server_reports import REPORTS_PERMISSION_ENTRIES

from .reports_helpers import ADMIN, FILES, Harness, build_plugin, client_of, sample_report, user

ROLES: dict[str, list[str]] = {
    "none": [],
    "reader": ["reports:read"],
    "runner": ["reports:read", "reports:run"],
    "writer": ["reports:read", "reports:write", "data:query"],
    "writerSecret": ["reports:read", "reports:write", "data:query", "data:secret"],
    "writerNoData": ["reports:read", "reports:write"],
    "admin": ["reports:read", "reports:write", "reports:admin", "data:query"],
    "scheduler": ["reports:read", "reports:run", "reports:schedule"],
    "billing": ["reports:read", "reports:run", "billing.view"],
    "root": ["reports:read", "reports:run", "reports:write", "reports:schedule", "reports:admin", "data:query", "data:secret"],
}


def holders(*needs: str) -> list[str]:
    return [r for r, perms in ROLES.items() if all(n in perms for n in needs)]


def as_role(role: str) -> dict[str, str]:
    return user(*ROLES[role], name=role)


@pytest.fixture()
async def env(tmp_path):
    def configure(b, explorer):
        b.add_data_source("app.h", lambda p, c: {"columns": ["a"], "rows": [[1]]})
        b.add_report({"id": "app.secret", "title": "Secret", "requiredPermission": "billing.view", "parameters": [],
                      "datasets": [{"id": "d", "source": {"provider": "code", "source": "app.h"}}], "blocks": [{"id": "t", "type": "table", "dataset": "d"}]})

    h: Harness = build_plugin(str(tmp_path), configure=configure, scheduler=object())
    async with client_of(h.plugin) as c:
        async def call(method, path, role=None, body=None, **kw):
            headers = as_role(role) if role else None
            return await c.request(method, f"{ADMIN}{path}", headers=headers, json=body, **kw)

        assert (await call("POST", "", "root", sample_report())).status_code == 201
        yield SimpleNamespace(h=h, c=c, call=call, explorer=h.explorer, audit=h.audit)
    h.plugin.dispose()


def test_the_five_permissions_are_in_the_catalog_in_the_group_reports(tmp_path):
    h = build_plugin(str(tmp_path))
    entries = h.plugin.permissions
    assert [e["name"] for e in entries] == ["reports:read", "reports:run", "reports:write", "reports:schedule", "reports:admin"]
    assert entries == REPORTS_PERMISSION_ENTRIES
    assert all(e["group"] == "Reports" and len(e["description"]) > 10 for e in entries)
    # the plugin declares reports:read for its route prefix; the service checks run, write, schedule and admin per action
    rp = h.plugin.route_permissions
    assert [(r.path, r.read, r.write) for r in rp] == [(ADMIN, "reports:read", "reports:read")]


async def test_every_route_refuses_a_missing_session_401_and_a_role_without_the_right_403(env):
    read, run, write = holders("reports:read"), holders("reports:run"), holders("reports:write", "data:query")
    model = {"from": {"table": "orders"}, "columns": [{"column": "id"}]}
    routes = [
        ("GET", "", None, read),
        ("GET", "/categories", None, read),
        ("GET", "/sales", None, read),
        ("GET", "/sales/definition", None, read),
        ("GET", "/sales/runs", None, read),
        ("GET", "/sales/runs/none", None, read),
        ("PUT", "/sales/favorite", None, read),
        ("DELETE", "/sales/favorite", None, read),
        ("POST", "/sales/run", {}, run),
        ("GET", "/sales/export?format=json", None, run),
        ("GET", "/sales/runs/none/export?format=json", None, run),
        ("POST", "/sales/runs/none/link", {"format": "json"}, run),
        ("POST", "/preview", {"definition": sample_report(id="p")}, write),
        ("POST", "/compile", {"provider": "data-explorer", "source": "main", "model": model}, write),
        ("GET", "/providers", None, holders("reports:write")),
        ("GET", "/sources", None, holders("reports:write")),
        ("GET", "/sources?provider=data-explorer", None, holders("reports:write")),
        ("GET", "/sources/data-explorer/main/schema", None, write),
        ("POST", "", sample_report(id="created-by-role"), write),
        ("PUT", "/ghost", sample_report(id="ghost", version=1), holders("reports:write")),
        ("DELETE", "/ghost", None, holders("reports:write")),
        ("POST", "/import", {"definition": sample_report(id="imported-by-role")}, write),
        ("POST", "/sales/duplicate", {}, write),
        ("GET", "/sales/schedules", None, holders("reports:schedule")),
        ("POST", "/sales/schedules", {"name": "x", "cron": "0 9 * * 1"}, holders("reports:schedule")),
        ("PUT", "/sales/schedules/x", {}, holders("reports:schedule")),
        ("DELETE", "/sales/schedules/x", None, holders("reports:schedule")),
        ("POST", "/sales/schedules/x/run-now", None, holders("reports:schedule")),
    ]
    for method, path, body, allowed in routes:
        assert (await env.call(method, path, None, body)).status_code == 401, f"{method} {path} without a session"
        for role in ROLES:
            res = await env.call(method, path, role, body)
            if role in allowed:
                assert res.status_code != 403, f"{role} {method} {path}: {res.text}"
            else:
                assert res.status_code == 403, f"{role} {method} {path}: {res.status_code} {res.text}"


async def test_a_403_of_the_service_has_the_error_body(env):
    res = await env.call("POST", "/sales/run", "reader", {})
    assert res.status_code == 403 and res.json()["code"] == "forbidden" and "reports:run" in res.json()["error"]
    # the middleware refuses a caller without reports:read before the plugin is reached
    assert (await env.call("GET", "", "none")).status_code == 403


async def test_a_reports_run_holder_runs_and_exports_without_data_rights_but_cannot_write_or_preview(env):
    run = await env.call("POST", "/sales/run", "runner", {})
    assert run.status_code == 200 and run.json()["status"] == "completed"
    # the data explorer was asked as the plugin (no caller), so the runner needs no data:query
    assert env.explorer.calls[0].caller is None
    assert env.explorer.can_query(SimpleNamespace(has_permission=lambda p: p in ROLES["runner"]), "main") is False
    assert (await env.call("GET", "/sales/export?format=csv", "runner")).status_code == 200
    assert (await env.call("POST", "/preview", "runner", {"definition": sample_report(id="x")})).status_code == 403
    assert (await env.call("POST", "", "runner", sample_report(id="x"))).status_code == 403
    exported = next(a for a in env.audit if a["event"] == "reports.export")
    assert exported["username"] == "runner"
    assert run.json()["user"] == "runner"


async def test_writing_previewing_importing_and_duplicating_need_the_right_to_query_the_source(env):
    on_secret = sample_report(id="on-secret", datasets=[{"id": "daily", "source": {"provider": "data-explorer", "source": "secret", "query": "select 1"}}], blocks=[])
    on_main = sample_report(id="on-main")
    for route, secret_body, main_body in (("", on_secret, on_main), ("/preview", {"definition": on_secret}, {"definition": on_main}),
                                          ("/import", {"definition": on_secret}, {"definition": on_main})):
        refused = await env.call("POST", route, "writer", secret_body)
        assert (refused.status_code, refused.json()["code"], refused.json()["source"], refused.json()["provider"]) == (403, "source_forbidden", "secret", "data-explorer"), route
        assert (await env.call("POST", route, "writerNoData", main_body)).json()["code"] == "source_forbidden", route
    assert (await env.call("POST", "", "writerSecret", on_secret)).status_code == 201
    assert (await env.call("POST", "/sales/duplicate", "writerNoData", {})).json()["code"] == "source_forbidden"
    assert (await env.call("POST", "/sales/duplicate", "writer", {})).status_code == 201


async def test_source_rights_are_checked_before_the_id_is_looked_up(env):
    # an existing id: a caller without data rights learns nothing about it
    taken = sample_report()
    assert (await env.call("POST", "", "writerNoData", taken)).json()["code"] == "source_forbidden"
    assert (await env.call("POST", "/import", "writerNoData", {"definition": taken, "overwrite": True})).json()["code"] == "source_forbidden"
    assert (await env.call("POST", "/sales/duplicate", "writerNoData", {"id": "sales"})).json()["code"] == "source_forbidden"
    assert (await env.call("POST", "", "writer", taken)).json()["code"] == "id_taken"
    assert (await env.call("POST", "/sales/duplicate", "writer", {"id": "sales"})).json()["code"] == "id_taken"
    # an update of a report the caller cannot read the sources of
    current = (await env.call("GET", "/sales", "reader")).json()
    assert (await env.call("PUT", "/sales", "writerNoData", {**current, "title": "T"})).json()["code"] == "source_forbidden"


async def test_compile_sources_and_schema_follow_the_data_explorers_rights(env):
    model = {"from": {"table": "orders"}, "columns": [{"column": "id"}]}
    refused = await env.call("POST", "/compile", "writer", {"provider": "data-explorer", "source": "secret", "model": model})
    assert (refused.status_code, refused.json()["code"]) == (403, "source_forbidden")
    assert (await env.call("POST", "/compile", "writerSecret", {"provider": "data-explorer", "source": "secret", "model": model})).status_code == 200
    assert [s["id"] for s in (await env.call("GET", "/sources?provider=data-explorer", "writer")).json()] == ["main", "cache"]
    assert [s["id"] for s in (await env.call("GET", "/sources?provider=data-explorer", "writerSecret")).json()] == ["main", "secret", "cache"]
    assert (await env.call("GET", "/sources/data-explorer/secret/schema", "writer")).json()["code"] == "source_forbidden"
    assert (await env.call("GET", "/sources/data-explorer/secret/schema", "writerSecret")).status_code == 200
    assert (await env.call("GET", "/sources?provider=data-explorer", "writerNoData")).json() == []


async def test_handler_datasets_need_reports_admin(env):
    handler = sample_report(id="by-handler", datasets=[{"id": "d", "source": {"provider": "code", "source": "app.h"}}], blocks=[])
    refused = await env.call("POST", "", "writer", handler)
    assert (refused.status_code, refused.json()["code"]) == (403, "source_forbidden")
    assert (await env.call("POST", "/preview", "writer", {"definition": handler})).json()["code"] == "source_forbidden"
    assert (await env.call("POST", "", "admin", handler)).status_code == 201
    assert (await env.call("GET", "/sources?provider=code", "writer")).json() == []
    assert [s["id"] for s in (await env.call("GET", "/sources?provider=code", "admin")).json()] == ["app.h"]
    # a reports:run holder runs it all the same
    assert (await env.call("POST", "/by-handler/run", "runner", {})).json()["status"] == "completed"


async def test_a_report_with_required_permission_is_hidden_from_and_refused_to_those_without_it(env):
    assert [i["id"] for i in (await env.call("GET", "", "runner")).json()["items"]] == ["sales"]
    assert (await env.call("GET", "", "runner")).json()["total"] == 1
    assert [i["id"] for i in (await env.call("GET", "", "billing")).json()["items"]] == ["sales", "app.secret"]
    assert (await env.call("GET", "/app.secret", "runner")).status_code == 403
    assert (await env.call("POST", "/app.secret/run", "runner", {})).status_code == 403
    assert (await env.call("GET", "/app.secret/export?format=json", "runner")).status_code == 403
    assert (await env.call("GET", "/app.secret/runs", "runner")).status_code == 403
    assert (await env.call("PUT", "/app.secret/favorite", "runner")).status_code == 403
    assert (await env.call("POST", "/app.secret/run", "billing", {})).status_code == 200
    assert (await env.call("GET", "/app.secret", "billing")).status_code == 200
    assert (await env.call("GET", "/categories", "runner")).status_code == 200
    assert (await env.call("GET", "/app.secret/definition", "runner")).status_code == 403


async def test_the_signed_file_link_works_without_a_session_and_the_api_behind_it_does_not(env):
    await env.call("GET", "/sales/export?format=html", "runner")
    run_id = (await env.call("GET", "/sales/runs", "reader")).json()["items"][0]["id"]
    link = (await env.call("POST", f"/sales/runs/{run_id}/link", "runner", {"format": "html"})).json()
    assert (await env.c.get(link["url"].replace("http://test", ""))).status_code == 200
    assert (await env.c.get(f"{ADMIN}/sales")).status_code == 401
    assert (await env.c.get(f"{FILES}/x.y")).status_code == 404
    # making a link needs reports:run
    assert (await env.call("POST", f"/sales/runs/{run_id}/link", "reader", {"format": "html"})).status_code == 403


async def test_schedules_need_reports_schedule_and_the_jobs_plugin(env, tmp_path):
    assert (await env.call("GET", "/sales/schedules", "runner")).status_code == 403
    assert (await env.call("GET", "/sales/schedules", "scheduler")).json() == []
    # without a scheduler: the permission is checked first, then 409 jobs_unavailable
    h = build_plugin(str(tmp_path) + "-nojobs")
    async with client_of(h.plugin) as c:
        await c.post(ADMIN, json=sample_report(), headers=as_role("root"))
        assert (await c.get(f"{ADMIN}/sales/schedules", headers=as_role("runner"))).status_code == 403
        res = await c.get(f"{ADMIN}/sales/schedules", headers=as_role("scheduler"))
        assert (res.status_code, res.json()["code"]) == (409, "jobs_unavailable")


async def test_favorites_are_kept_per_signed_in_user(env):
    assert (await env.call("PUT", "/sales/favorite", "reader")).status_code == 204
    assert [i["id"] for i in (await env.call("GET", "?favorite=true", "reader")).json()["items"]] == ["sales"]
    assert (await env.call("GET", "?favorite=true", "runner")).json()["total"] == 0
