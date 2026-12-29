"""The reports admin API (contract section 11) on the memory and SQLite stores: definitions, runs, exports, downloads, favorites,
previews, compile, ids and error bodies.  Ported from the Node ``reports-api`` tests."""

from __future__ import annotations

import json
import os
import sqlite3
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from qodalis_server_reports import RESERVED_IDS

from .reports_helpers import ADMIN, EVERYTHING, STORE_KINDS, Clock, FakeExplorer, build_plugin, client_of, sample_report


@pytest.fixture(params=STORE_KINDS)
def kind(request):
    return request.param


async def start(tmp_path, kind="memory", **options):
    h = build_plugin(str(tmp_path), kind, **options)
    client = client_of(h.plugin, headers=EVERYTHING)
    await client.__aenter__()
    return SimpleNamespace(h=h, c=client, plugin=h.plugin, explorer=h.explorer, audit=h.audit, clock=h.clock, dir=str(tmp_path))


@pytest.fixture()
async def env(tmp_path, kind):
    e = await start(tmp_path, kind)
    yield e
    await e.c.__aexit__(None, None, None)
    e.plugin.dispose()


async def get(env, path, **kw):
    return await env.c.get(f"{ADMIN}{path}", **kw)


async def post(env, path, body=None):
    return await env.c.post(f"{ADMIN}{path}", json=body)


async def put(env, path, body=None):
    return await env.c.put(f"{ADMIN}{path}", json=body)


async def create(env, **over):
    res = await post(env, "", sample_report(**over))
    assert res.status_code == 201, res.text
    return res.json()


async def test_creates_lists_reads_updates_duplicates_and_deletes_a_ui_report(env):
    created = await post(env, "", sample_report())
    assert created.status_code == 201
    assert created.json() | {} and created.json()["id"] == "sales"
    assert (created.json()["origin"], created.json()["version"], created.json()["createdAt"]) == ("ui", 1, "2026-12-19T10:30:00.000Z")
    assert (await post(env, "", sample_report())).json()["code"] == "id_taken"
    await create(env, id="costs", title="Costs", category="Finance")
    await create(env, id="users", title="Users", category="Product")

    listing = (await get(env, "")).json()
    assert listing["total"] == 3
    assert [i["id"] for i in listing["items"]] == ["costs", "sales", "users"]
    first = listing["items"][0]
    assert (first["origin"], first["favorite"], first["datasets"], first["blocks"], first["parameters"]) == ("ui", False, 1, 3, 1)
    assert "source" not in first and "datasetsList" not in first
    assert [i["id"] for i in (await get(env, "/?size=2&page=2")).json()["items"]] == ["users"]
    assert (await get(env, "?category=Product")).json()["total"] == 1
    assert [i["id"] for i in (await get(env, "?q=cost")).json()["items"]] == ["costs"]
    assert (await get(env, "?origin=code")).json()["total"] == 0
    assert (await get(env, "/categories")).json() == ["Finance", "Product"]

    got = (await get(env, "/sales")).json()
    assert "select day" in got["datasets"][0]["source"]["query"]
    updated = await put(env, "/sales", {**got, "title": "Sales 2"})
    assert (updated.json()["title"], updated.json()["version"]) == ("Sales 2", 2)
    stale = await put(env, "/sales", {**got, "title": "Again"})
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_version")
    assert stale.json()["version"] == 2 and "error" in stale.json()
    assert (await put(env, "/nope", {**got, "id": "nope"})).status_code == 404
    assert (await put(env, "/sales", {**got, "version": None})).json()["code"] in ("stale_version", "invalid_definition")

    copy = await post(env, "/sales/duplicate", {"title": "Copy of sales"})
    assert (copy.status_code, copy.json()["id"], copy.json()["title"], copy.json()["version"]) == (201, "sales-copy", "Copy of sales", 1)
    again = await post(env, "/sales/duplicate", None)
    assert again.json()["id"] == "sales-copy2" and again.json()["title"] == "Sales 2 (copy)"
    assert (await post(env, "/sales/duplicate", {"id": "sales-copy"})).json()["code"] == "id_taken"
    definition = await get(env, "/sales/definition")
    assert 'filename="sales.json"' in definition.headers["content-disposition"] and "filename*=UTF-8''sales.json" in definition.headers["content-disposition"]
    assert definition.json()["id"] == "sales"

    assert (await env.c.delete(f"{ADMIN}/costs")).status_code == 204
    assert (await get(env, "/costs")).status_code == 404
    assert {"reports.report.create", "reports.report.update", "reports.report.duplicate", "reports.report.delete"} <= {a["event"] for a in env.audit}


async def test_paging_is_bounded(env):
    for i in range(3):
        await create(env, id=f"r{i}", title=f"R{i}")
    assert (await get(env, "?size=1000")).json()["total"] == 3
    page = (await get(env, "?size=1&page=3")).json()
    assert [i["id"] for i in page["items"]] == ["r2"] and page["total"] == 3
    assert (await get(env, "?page=9")).json() == {"items": [], "total": 3}


async def test_a_code_report_is_listed_runnable_and_read_only_and_a_handler_source_feeds_it(tmp_path, kind):
    def configure(b, _explorer):
        b.add_data_source("app.stats", lambda params, ctx: {"columns": ["plan", "n"], "rows": [["free", 10], ["pro", 3], [str(params.get("country") or "any"), 1]]})
        b.add_report({"id": "app.plans", "title": "Plans", "parameters": [{"key": "country", "label": "Country", "type": "string"}],
                      "datasets": [{"id": "plans", "source": {"provider": "code", "source": "app.stats"}}],
                      "blocks": [{"id": "by", "type": "chart", "dataset": "plans", "chart": {"kind": "donut", "x": "plan", "series": [{"column": "n"}]}}]})

    env = await start(tmp_path, kind, configure=configure)
    try:
        item = (await get(env, "")).json()["items"][0]
        assert (item["id"], item["origin"]) == ("app.plans", "code")
        run = (await post(env, "/app.plans/run", {"params": {"country": "RO"}})).json()
        assert run["status"] == "completed"
        assert run["datasets"]["plans"]["rows"][2] == ["RO", 1]
        assert run["charts"]["by"]["kind"] == "donut" and run["charts"]["by"]["categories"] == ["free", "pro", "RO"] and run["charts"]["by"]["total"] == 14
        assert (await post(env, "", sample_report(id="app.plans"))).json()["code"] == "id_taken"
        full = (await get(env, "/app.plans")).json()
        for res in (await put(env, "/app.plans", full), await env.c.delete(f"{ADMIN}/app.plans")):
            assert (res.status_code, res.json()["code"]) == (409, "code_report")
        # a code report can be duplicated into a UI report (its handler datasets need reports:admin: held here)
        copy = (await post(env, "/app.plans/duplicate", {})).json()
        assert (copy["id"], copy["origin"]) == ("app.plans-copy", "ui")
        assert (await post(env, "/import", {"definition": full, "overwrite": True})).json()["code"] == "code_report"
        assert (await get(env, "?origin=code")).json()["total"] == 1
    finally:
        await env.c.__aexit__(None, None, None)


async def test_imports_a_definition_and_refuses_an_invalid_one_with_its_path(env):
    definition = sample_report(id="imported")
    assert (await post(env, "/import", {"definition": definition})).status_code == 201
    assert (await post(env, "/import", {"definition": definition})).json()["code"] == "id_taken"
    over = (await post(env, "/import", {"definition": {**definition, "title": "Replaced"}, "overwrite": True})).json()
    assert (over["title"], over["version"]) == ("Replaced", 2)
    assert (await post(env, "/import", {})).json()["code"] == "invalid_definition"
    bad = await post(env, "", sample_report(id="bad", blocks=[{"id": "x", "type": "stat", "dataset": "nope", "value": "a"}]))
    assert (bad.status_code, bad.json()["code"], bad.json()["path"]) == (400, "invalid_definition", "blocks[0].dataset")
    assert "error" in bad.json()
    garbage = await env.c.post(f"{ADMIN}", content=b"{nope", headers={"content-type": "application/json"})
    assert (garbage.status_code, garbage.json()["code"]) == (400, "invalid_definition")


@pytest.mark.parametrize("reserved", RESERVED_IDS)
async def test_reserved_ids_cannot_be_taken(env, reserved):
    res = await post(env, "", sample_report(id=reserved))
    assert (res.status_code, res.json()["code"]) == (400, "invalid_definition")
    assert res.json()["path"] == "id"
    assert (await post(env, "/import", {"definition": sample_report(id=reserved)})).json()["code"] == "invalid_definition"


def test_providers_is_a_reserved_id():
    assert "providers" in RESERVED_IDS


async def test_runs_a_report_parameters_bound_by_name_presets_resolved_stats_errors_and_stored_without_rows(env):
    await create(env)
    res = await post(env, "/sales/run", {"params": {"range": "last-7-days"}, "timeZone": "Europe/Chisinau"})
    assert res.status_code == 200
    run = res.json()
    assert (run["reportId"], run["status"], run["timeZone"], run["trigger"], run["reportVersion"]) == ("sales", "completed", "Europe/Chisinau", "manual", 1)
    assert run["params"]["range"] == {"from": "2026-12-12T22:00:00.000Z", "to": "2026-12-19T22:00:00.000Z"}
    assert run["stats"]["total"]["value"] == 15
    assert len(run["charts"]["trend"]["categories"]) == 7
    call = env.explorer.calls[0]
    assert (call.source, call.origin, call.max_rows) == ("main", "reports", 50000)
    assert call.caller is None
    # only the names the query uses are bound
    assert sorted(call.parameters) == ["range_from", "range_to"]
    assert call.parameters["range_from"] == "2026-12-12T22:00:00.000Z"

    runs = (await get(env, "/sales/runs")).json()
    assert runs["total"] == 1
    assert (runs["items"][0]["id"], runs["items"][0]["status"], runs["items"][0]["stats"]["total"]["value"]) == (run["id"], "completed", 15)
    assert runs["items"][0]["rowsKept"] is False and "datasets" not in runs["items"][0]
    stored = (await get(env, f"/sales/runs/{run['id']}")).json()
    assert (stored["id"], stored["rowsKept"]) == (run["id"], False)
    assert stored["datasets"]["daily"]["rowCount"] == 2 and stored["datasets"]["daily"]["rows"] == []
    assert len(stored["charts"]["trend"]["categories"]) == 7
    assert (await get(env, "/sales/runs/nope")).status_code == 404
    assert (await get(env, "/nope/runs")).status_code == 404

    bad = (await post(env, "/sales/run", {"params": {"range": "someday"}})).json()
    assert (bad["code"], bad["parameter"]) == ("invalid_parameter", "range")
    env.explorer.answer = lambda r: {"success": False, "error": "boom", "error_code": "read_only", "rows": []}
    failed = (await post(env, "/sales/run", {})).json()
    assert failed["status"] == "failed" and failed["datasets"]["daily"]["error"]["code"] == "read_only"
    assert (await post(env, "/nope/run", {})).status_code == 404
    assert (await post(env, "/sales/run", None)).status_code == 200


async def test_a_run_really_queries_sqlite_when_the_explorer_has_a_database(env):
    db = sqlite3.connect(":memory:")
    db.execute("create table sales (day text, amount integer)")
    db.executemany("insert into sales values (?, ?)", [("2026-12-14T10:00:00Z", 10), ("2026-12-15T10:00:00Z", 5), ("2026-11-01T10:00:00Z", 99)])
    env.explorer.db = db
    await create(env)
    run = (await post(env, "/sales/run", {"params": {"range": "last-7-days"}})).json()
    assert run["status"] == "completed" and run["datasets"]["daily"]["rowCount"] == 2
    assert run["stats"]["total"]["value"] == 15


async def test_a_builder_dataset_is_compiled_for_the_source_dialect_and_run_with_its_bound_values(env):
    model = {"from": {"table": "orders"}, "columns": [{"column": "created_at", "bucket": "day", "as": "day"}, {"column": "total", "aggregate": "sum", "as": "amount"}],
             "where": [{"column": "created_at", "op": "inRange", "value": {"param": "range"}}]}
    await create(env, id="built", datasets=[{"id": "daily", "source": {"provider": "data-explorer", "source": "main", "model": model}}],
                 blocks=[{"id": "total", "type": "stat", "dataset": "daily", "value": "amount"}])
    run = (await post(env, "/built/run", {"params": {"range": {"from": "2026-12-01", "to": "2026-12-08"}}})).json()
    assert run["status"] == "completed", run
    call = env.explorer.calls[0]
    assert 'date("orders"."created_at") AS "day"' in call.query
    assert '"orders"."created_at" >= @p0 AND "orders"."created_at" < @p1' in call.query
    assert call.parameters == {"p0": "2026-12-01T00:00:00.000Z", "p1": "2026-12-08T00:00:00.000Z"}

    compiled = await post(env, "/compile", {"provider": "data-explorer", "source": "secret", "model": model})
    assert compiled.status_code == 200
    body = compiled.json()
    assert set(body) == {"query", "language", "parameters"} and body["language"] == "sql"
    # a timestamptz column of a postgres source is bucketed in UTC
    assert """date_trunc('day', "orders"."created_at", 'UTC')""" in body["query"]
    assert body["parameters"] == {"p0": None, "p1": None}
    unknown = (await post(env, "/compile", {"provider": "data-explorer", "source": "main", "model": {**model, "columns": [{"column": "nope"}]}})).json()
    assert (unknown["code"], unknown["column"]) == ("unknown_column", "nope")
    assert (await post(env, "/compile", {"provider": "data-explorer", "source": "cache", "model": model})).json()["code"] == "builder_unsupported"
    assert (await post(env, "/compile", {"provider": "data-explorer", "source": "zzz", "model": model})).json()["code"] == "unknown_source"
    assert (await post(env, "/compile", {"provider": "data-explorer", "source": "main"})).json()["code"] == "invalid_definition"


async def test_previews_without_storing_and_caps_the_rows(env):
    preview = await post(env, "/preview", {"definition": sample_report(id="draft"), "params": {"range": "today"}, "maxRows": 5000})
    assert preview.status_code == 200 and preview.json()["status"] == "completed"
    assert env.explorer.calls[0].max_rows == 200
    assert (await get(env, "/draft")).status_code == 404
    assert (await get(env, "/draft/runs")).status_code == 404
    await post(env, "/preview", {"definition": sample_report(id="draft"), "maxRows": 7})
    assert env.explorer.calls[1].max_rows == 7
    assert (await post(env, "/preview", {})).json()["code"] == "invalid_definition"


async def test_exports_the_file_with_content_disposition_and_stores_the_run_with_rows_and_the_file(env):
    await create(env)
    params = quote(json.dumps({"range": "last-7-days"}))
    csv = await get(env, f"/sales/export?format=csv&dataset=daily&params={params}")
    assert csv.status_code == 200
    assert csv.headers["content-type"] == "text/csv; charset=utf-8"
    assert csv.headers["content-disposition"] == "attachment; filename=\"sales-daily-2026-12-19-1030.csv\"; filename*=UTF-8''sales-daily-2026-12-19-1030.csv"
    assert csv.content.decode("utf-8") == "﻿Day,Amount\r\n2026-12-14T10:00:00Z,10\r\n2026-12-15T10:00:00Z,5\r\n"
    assert env.explorer.calls[0].parameters["range_from"] == "2026-12-13T00:00:00.000Z"

    runs = (await get(env, "/sales/runs")).json()
    assert runs["items"][0]["trigger"] == "export"
    assert [(f["format"], f["name"]) for f in runs["items"][0]["files"]] == [("csv", "sales-daily-2026-12-19-1030.csv")]
    run_id = runs["items"][0]["id"]
    assert (await get(env, f"/sales/runs/{run_id}")).json()["rowsKept"] is True
    assert os.path.exists(os.path.join(env.dir, "files", run_id, "sales-daily-2026-12-19-1030.csv"))

    # another format of the stored run, without running the report again
    before = len(env.explorer.calls)
    html = await get(env, f"/sales/runs/{run_id}/export?format=html")
    assert html.status_code == 200 and "<title>Sales</title>" in html.text
    assert len(env.explorer.calls) == before
    # the file made earlier is served from its cache (same bytes)
    again = await get(env, f"/sales/runs/{run_id}/export?format=csv&dataset=daily")
    assert again.content == csv.content
    # one usable dataset: a single CSV even without dataset=
    single = await get(env, "/sales/export?format=csv")
    assert single.headers["content-type"] == "text/csv; charset=utf-8"
    for fmt, kind_ in (("json", "application/json"), ("svg", "image/svg+xml")):
        res = await get(env, f"/sales/export?format={fmt}" + ("&block=trend" if fmt == "svg" else ""))
        assert res.status_code == 200 and res.headers["content-type"].startswith(kind_), res.text
        assert res.headers["content-disposition"].startswith("attachment; filename=")
    assert (await get(env, "/sales/export?format=pdf")).json()["code"] == "format_unavailable"
    assert (await get(env, "/sales/export")).json()["code"] == "format_unavailable"
    assert (await get(env, "/sales/export?format=csv&params=%7Bnot-json")).json()["code"] == "invalid_parameter"
    assert (await get(env, "/sales/export?format=csv&params=%5B1%5D")).json()["code"] == "invalid_parameter"
    assert len([a for a in env.audit if a["event"] == "reports.export"]) >= 3


async def test_the_params_of_an_export_are_url_encoded_json(env):
    await create(env)
    params = quote(json.dumps({"range": {"from": "2026-12-01", "to": "2026-12-03"}}), safe="")
    res = await get(env, f"/sales/export?format=json&params={params}")
    assert res.status_code == 200
    assert res.json()["params"]["range"] == {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-03T00:00:00.000Z"}


async def test_export_names_use_the_time_zone_of_the_run(env):
    await create(env)
    res = await get(env, f"/sales/export?format=csv&timeZone={quote('Europe/Chisinau')}")
    assert "sales-2026-12-19-1230.csv" in res.headers["content-disposition"]


def test_a_non_ascii_file_name_gets_an_ascii_fallback_and_filename_star():
    from qodalis_server_reports.controller import send_file
    from qodalis_server_reports.service import ExportedFile

    header = send_file(ExportedFile('r\u00e9sum\u00e9 "x".csv', "text/csv", b"a", {})).headers["content-disposition"]
    assert header.startswith('attachment; filename="r_sum_ _x_.csv"; ')
    assert "filename*=UTF-8''r%C3%A9sum%C3%A9%20%22x%22.csv" in header


async def test_a_run_that_was_not_exported_has_no_rows_to_export_but_its_summary_stays(env):
    await create(env)
    run = (await post(env, "/sales/run", {})).json()
    res = await get(env, f"/sales/runs/{run['id']}/export?format=csv")
    assert (res.status_code, res.json()["code"]) == (404, "not_found")
    assert (await get(env, f"/sales/runs/{run['id']}")).json()["datasets"]["daily"]["rowCount"] == 2
    assert (await get(env, f"/sales/runs/{run['id']}/export?format=pdf")).json()["code"] == "format_unavailable"
    assert (await get(env, "/sales/runs/nope/export?format=csv")).status_code == 404


async def test_a_stored_run_of_another_report_is_not_found(env):
    await create(env)
    await create(env, id="other", title="Other")
    run = (await post(env, "/sales/run", {})).json()
    assert (await get(env, f"/other/runs/{run['id']}")).status_code == 404
    assert (await get(env, f"/other/runs/{run['id']}/export?format=json")).status_code == 404


async def test_signed_links_work_through_the_api(env):
    await create(env)
    await get(env, "/sales/export?format=html")
    run_id = (await get(env, "/sales/runs")).json()["items"][0]["id"]
    made = await post(env, f"/sales/runs/{run_id}/link", {"format": "html", "expiresInHours": 2})
    assert made.status_code == 201
    body = made.json()
    assert set(body) == {"url", "token", "expiresAt", "name"} and body["expiresAt"] == "2026-12-19T12:30:00.000Z"
    assert body["name"] == "sales-2026-12-19-1030.html"
    assert body["url"] == f"http://test/api/qd/reports/files/{body['token']}"
    ok = await env.c.get(body["url"].replace("http://test", ""), headers={"X-User": "", "X-Perms": ""})
    assert ok.status_code == 200 and "attachment" in ok.headers["content-disposition"] and "<title>Sales</title>" in ok.text
    assert any(a["event"] == "reports.link.create" for a in env.audit)
    assert (await post(env, f"/sales/runs/{run_id}/link", {"format": "pdf"})).json()["code"] == "format_unavailable"
    assert (await post(env, "/sales/runs/nope/link", {"format": "html"})).status_code == 404


async def test_favorites_are_per_user(env):
    await create(env)
    assert (await put(env, "/sales/favorite")).status_code == 204
    assert [(i["id"], i["favorite"]) for i in (await get(env, "?favorite=true")).json()["items"]] == [("sales", True)]
    other = {"X-User": "bob", "X-Perms": EVERYTHING["X-Perms"]}
    assert (await get(env, "?favorite=true", headers=other)).json()["total"] == 0
    assert (await env.c.delete(f"{ADMIN}/sales/favorite")).status_code == 204
    assert (await get(env, "?favorite=true")).json()["total"] == 0
    assert (await put(env, "/nope/favorite")).status_code == 404


async def test_retention_deletes_old_runs_and_their_files_and_deleting_a_report_removes_its_runs_and_files(env):
    await create(env)
    await get(env, "/sales/export?format=html")
    await post(env, "/sales/run", {})
    old = next(r for r in (await get(env, "/sales/runs")).json()["items"] if r["trigger"] == "export")
    assert os.path.exists(os.path.join(env.dir, "files", old["id"]))
    env.clock.set("2027-02-01T00:00:00Z")
    assert await env.plugin.service.cleanup() == 2
    assert (await get(env, "/sales/runs")).json()["total"] == 0
    assert not os.path.exists(os.path.join(env.dir, "files", old["id"]))

    await get(env, "/sales/export?format=json")
    run_id = (await get(env, "/sales/runs")).json()["items"][0]["id"]
    assert os.path.exists(os.path.join(env.dir, "files", run_id))
    await env.c.delete(f"{ADMIN}/sales")
    assert not os.path.exists(os.path.join(env.dir, "files", run_id))


async def test_capabilities_say_what_is_available(env):
    caps = env.plugin.capabilities()["reports"]
    assert [f["format"] for f in caps["formats"]] == ["csv", "json", "html", "svg"]
    assert {k: caps[k] for k in ("schedules", "delivery", "builder", "attachments")} == {"schedules": False, "delivery": [], "builder": True, "attachments": False}
    assert all(set(f) == {"format", "title", "contentType"} for f in caps["formats"])
    scheduled = build_plugin(env.dir + "-s", scheduler=object())
    assert scheduled.plugin.capabilities()["reports"]["schedules"] is True


async def test_without_the_data_explorer_the_builder_is_unavailable_and_a_dataset_on_a_source_is_refused_when_writing(tmp_path, kind):
    env = await start(tmp_path, kind, no_explorer=True)
    try:
        assert env.plugin.capabilities()["reports"]["builder"] is False
        res = await post(env, "", sample_report())
        assert (res.status_code, res.json()["code"]) == (403, "source_forbidden")
        assert [s for s in (await get(env, "/sources")).json() if s["provider"] == "data-explorer"] == []
        assert (await get(env, "/sources?provider=data-explorer")).json() == []
    finally:
        await env.c.__aexit__(None, None, None)


async def test_rows_beyond_max_rows_are_cut_and_the_dataset_says_truncated(tmp_path, kind):
    env = await start(tmp_path, kind, settings={"max_rows": 3})
    try:
        await create(env)
        env.explorer.answer = lambda r: {"rows": [[f"2026-12-1{i}T10:00:00Z", i] for i in range(5)]}
        run = (await post(env, "/sales/run", {})).json()
        assert run["datasets"]["daily"]["rowCount"] == 3 and run["datasets"]["daily"]["truncated"] is True
        assert env.explorer.calls[0].max_rows == 3
    finally:
        await env.c.__aexit__(None, None, None)


async def test_an_open_server_without_sign_in_lets_everything_through(tmp_path):
    h = build_plugin(str(tmp_path))
    async with client_of(h.plugin, open=True) as c:
        assert (await c.post(ADMIN, json=sample_report())).status_code == 201
        assert (await c.post(f"{ADMIN}/sales/run", json={})).status_code == 200
        assert (await c.put(f"{ADMIN}/sales/favorite")).status_code == 204
        assert (await c.get(f"{ADMIN}/sources")).status_code == 200


async def test_error_bodies_carry_error_and_code(env):
    for res in (await get(env, "/nope"), await get(env, "/nope/definition"), await post(env, "/nope/duplicate", {})):
        body = res.json()
        assert res.status_code == 404 and body["code"] == "not_found" and isinstance(body["error"], str)
        assert res.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method,path", [
    ("POST", "/sales/run"), ("POST", "/sales/duplicate"), ("POST", "/preview"), ("POST", "/compile"), ("POST", "/import"),
    ("POST", "/sales/runs/x/link"), ("POST", "/sales/schedules"),
])
async def test_a_malformed_or_non_object_body_is_a_400_never_a_500(env, method, path):
    await create(env)
    run_id = (await post(env, "/sales/run", {})).json()["id"]
    path = path.replace("/x/", f"/{run_id}/")
    for content in (b"{nope", b"[1]", b'"text"', b"5"):
        res = await env.c.request(method, f"{ADMIN}{path}", content=content, headers={"content-type": "application/json"})
        assert res.status_code in (400, 409), (content, res.status_code, res.text)
        assert "code" in res.json() and "error" in res.json()


async def test_params_that_are_not_an_object_are_invalid_parameter(env):
    await create(env)
    for res in (await post(env, "/sales/run", {"params": [1]}), await post(env, "/preview", {"definition": sample_report(id="d"), "params": "x"})):
        assert (res.status_code, res.json()["code"], res.json()["parameter"]) == (400, "invalid_parameter", "params")
    assert (await post(env, "/sales/run", {"timeZone": "Nope/Zone"})).json()["parameter"] == "timeZone"
