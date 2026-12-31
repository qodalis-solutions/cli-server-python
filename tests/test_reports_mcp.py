"""The reports plugin's MCP tools: the list in read-only vs write mode, reads, the export link, creating and updating (stale
version, validation paths), deleting, schedules with a fake scheduler, and permission refusal."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server.mcp.core import is_read_only_tool
from qodalis_server_reports import QdReportsBuilder
from qodalis_server_reports.mcp_tools import ReportsMcpToolProvider

READS = {"reports_list", "reports_get", "reports_run", "reports_export", "reports_run_status", "reports_providers", "reports_sources", "reports_schema", "reports_origins", "reports_compile"}
WRITES = {"reports_create", "reports_update", "reports_delete", "reports_preview",
          "reports_schedule_create", "reports_schedule_update", "reports_schedule_delete"}


class FakeScheduler:
    def __init__(self) -> None:
        self.jobs: dict[str, Any] = {}

    def register(self, job: Any, options: Any) -> str:
        self.jobs[options.id] = options
        return options.id

    async def unregister(self, job_id: str) -> bool:
        return self.jobs.pop(job_id, None) is not None

    async def update_options(self, job_id: str, **changes: Any) -> None:
        for k, v in changes.items():
            setattr(self.jobs[job_id], k, v)

    async def pause(self, job_id: str) -> None: ...
    async def resume(self, job_id: str) -> None: ...


def definition(**over: Any) -> dict[str, Any]:
    d = {"id": "sales", "title": "Sales", "parameters": [], "blocks": [{"id": "t", "type": "table", "dataset": "d"}],
         "datasets": [{"id": "d", "source": {"provider": "code", "source": "app.rows"}}]}
    d.update(over)
    return d


def setup(tmp_path: Any, scheduler: Any = None):
    builder = QdReportsBuilder().files_dir(str(tmp_path)).link_secret("k").public_base_url("https://x.test")
    builder.add_data_source("app.rows", lambda p, c: {"columns": ["a", "b"], "rows": [[i, i * 2] for i in range(80)]})
    if scheduler is not None:
        builder.use_jobs(scheduler)
    plugin = builder.build()
    return plugin.service, ReportsMcpToolProvider(plugin.service)


def auth(*permissions: str) -> Any:
    return SimpleNamespace(user=SimpleNamespace(id="u1", name="ann"), user_id="u1", user_name="ann", can=lambda p: p in permissions)


async def call(provider: Any, name: str, args: dict[str, Any] | None = None, ctx: Any = None) -> Any:
    ctx = ctx or McpCallContext()
    tool = next(t for t in provider.get_tools(ctx) if t.name == name)
    return await tool.call(args or {}, ctx)


def test_read_only_mode_leaves_the_tools_that_change_something_out(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    tools = p.get_tools(McpCallContext())
    assert {t.name for t in tools} == READS | WRITES
    assert {t.name for t in tools if is_read_only_tool(t)} == READS


@pytest.mark.asyncio
async def test_create_get_list_run_and_export_link(tmp_path: Any) -> None:
    s, p = setup(tmp_path)
    assert not (await call(p, "reports_create", {"definition": definition()})).is_error
    listed = await call(p, "reports_list", {})
    assert listed.structured["total"] == 1 and "sales: Sales" in listed.text
    assert (await call(p, "reports_get", {"id": "sales"})).structured["title"] == "Sales"
    run = await call(p, "reports_run", {"id": "sales"})
    ds = run.structured["datasets"]["d"]
    assert ds["rowCount"] == 80 and len(ds["rows"]) == 50 and ds["columns"] == ["a", "b"]
    link = await call(p, "reports_export", {"id": "sales", "format": "csv"})
    assert link.structured["url"].startswith("https://x.test/api/qd/reports/files/")
    token = link.structured["url"].rsplit("/", 1)[1]
    assert (await s.file_by_token(token)).bytes.startswith(b"\xef\xbb\xbf")


@pytest.mark.asyncio
async def test_providers_sources_and_unknown_format(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    assert {x["id"] for x in (await call(p, "reports_providers")).structured["items"]} == {"data-explorer", "code"}
    assert (await call(p, "reports_sources", {"provider": "code"})).structured["items"][0]["id"] == "app.rows"
    await call(p, "reports_create", {"definition": definition()})
    bad = await call(p, "reports_export", {"id": "sales", "format": "docx"})
    assert bad.is_error and bad.structured["code"] == "format_unavailable"


@pytest.mark.asyncio
async def test_update_needs_the_current_version_and_a_validation_error_names_the_path(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    created = (await call(p, "reports_create", {"definition": definition()})).structured
    stale = await call(p, "reports_update", {"definition": {**definition(title="New"), "version": 7}})
    assert stale.is_error and stale.structured["code"] == "stale_version"
    ok = await call(p, "reports_update", {"definition": {**definition(title="New"), "version": created["version"]}})
    assert ok.structured["title"] == "New" and ok.structured["version"] == created["version"] + 1
    invalid = await call(p, "reports_create", {"definition": definition(id="other", blocks=[{"id": "t", "type": "table", "dataset": "missing"}])})
    assert invalid.is_error and invalid.structured["code"] == "invalid_definition" and invalid.structured["path"]


@pytest.mark.asyncio
async def test_preview_compile_and_delete(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    pv = await call(p, "reports_preview", {"definition": definition(), "maxRows": 5})
    assert len(pv.structured["datasets"]["d"]["rows"]) == 5
    nocompile = await call(p, "reports_compile", {"provider": "code", "source": "app.rows", "model": {"from": {"table": "t"}, "columns": []}})
    assert nocompile.is_error and nocompile.structured["code"] == "builder_unsupported"
    await call(p, "reports_create", {"definition": definition()})
    assert (await call(p, "reports_delete", {"id": "sales"})).structured == {"deleted": "sales"}
    assert (await call(p, "reports_get", {"id": "sales"})).structured["code"] == "not_found"


@pytest.mark.asyncio
async def test_schedule_tools_with_a_fake_scheduler(tmp_path: Any) -> None:
    sched = FakeScheduler()
    _, p = setup(tmp_path, sched)
    await call(p, "reports_create", {"definition": definition()})
    made = (await call(p, "reports_schedule_create", {"reportId": "sales", "name": "Daily", "cron": "0 7 * * *", "timeZone": "Europe/Chisinau", "formats": ["csv"]})).structured
    job = sched.jobs[f"reports:schedule:{made['id']}"]
    assert job.schedule == "0 7 * * *" and job.time_zone == "Europe/Chisinau"
    upd = await call(p, "reports_schedule_update", {"reportId": "sales", "scheduleId": made["id"], "cron": "30 8 * * *"})
    assert upd.structured["cron"] == "30 8 * * *" and job.schedule == "30 8 * * *"
    assert (await call(p, "reports_schedule_delete", {"reportId": "sales", "scheduleId": made["id"]})).structured["deleted"] == made["id"]
    assert not sched.jobs
    nojobs = setup(tmp_path / "b")[1]
    await call(nojobs, "reports_create", {"definition": definition()})
    assert (await call(nojobs, "reports_schedule_create", {"reportId": "sales", "name": "x", "cron": "0 7 * * *"})).structured["code"] == "jobs_unavailable"


@pytest.mark.asyncio
async def test_permissions_are_refused(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    await call(p, "reports_create", {"definition": definition()})
    reader = McpCallContext(auth=auth("reports:read"))
    assert (await call(p, "reports_list", {}, reader)).structured["total"] == 1
    denied = await call(p, "reports_run", {"id": "sales"}, reader)
    assert denied.is_error and denied.structured["code"] == "forbidden"
    assert (await call(p, "reports_create", {"definition": definition(id="z")}, reader)).structured["code"] == "forbidden"
    runner = McpCallContext(auth=auth("reports:read", "reports:run"))
    assert not (await call(p, "reports_run", {"id": "sales"}, runner)).is_error


@pytest.mark.asyncio
async def test_authoring_reads_need_reports_write_and_a_definition_error_is_path_message(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    # listed only for a caller who has reports:write (the tool's permission), and the service refuses a direct call too
    reader = McpCallContext(auth=auth("reports:read", "reports:run"))
    for name, args in (("reports_providers", {}), ("reports_sources", {}), ("reports_schema", {"provider": "code", "source": "app.rows"})):
        denied = await call(p, name, args, reader)
        assert denied.is_error and denied.structured["code"] == "forbidden", name
        assert denied.text.startswith("forbidden: ")
    writer = McpCallContext(auth=auth("reports:read", "reports:write"))
    assert not (await call(p, "reports_providers", {}, writer)).is_error
    # a definition error: text ``path: message``, structured { error, code, path }
    bad = await call(p, "reports_create", {"definition": definition(blocks=[{"id": "t", "type": "table", "dataset": "missing"}])})
    assert bad.is_error and set(bad.structured) >= {"error", "code", "path"}
    assert bad.text == f"{bad.structured['path']}: {bad.structured['error']}" and bad.structured["path"]
    # an error without a path reads ``code: message``
    nf = await call(p, "reports_get", {"id": "nope"})
    assert nf.is_error and nf.text.startswith("not_found: ") and nf.structured["code"] == "not_found"


@pytest.mark.asyncio
async def test_an_unknown_provider_or_source_names_the_valid_ones(tmp_path: Any) -> None:
    _, p = setup(tmp_path)
    bad_provider = await call(p, "reports_schema", {"provider": "nope", "source": "x"})
    assert bad_provider.is_error and 'unknown data provider "nope"; providers: ' in bad_provider.text and "code" in bad_provider.text
    bad_source = await call(p, "reports_schema", {"provider": "code", "source": "nope"})
    assert bad_source.is_error and 'unknown source "nope" of the provider "code"; sources: ' in bad_source.text and "app.rows" in bad_source.text
    preview = await call(p, "reports_preview", {"definition": definition(datasets=[{"id": "d", "source": {"provider": "nope", "source": "s", "query": "q"}}], blocks=[])})
    assert preview.is_error and preview.structured["code"] == "unknown_source" and 'unknown data provider "nope"; providers: ' in preview.text


def test_valid_list_sorts_shows_at_most_20_and_marks_the_rest() -> None:
    from qodalis_server_reports.service import valid_list

    many = [f"p{i:02d}" for i in range(25)]
    assert valid_list("providers", ["b", "a"]) == "; providers: a, b"
    assert valid_list("providers", many) == f"; providers: {', '.join(many[:20])}, …"
    assert valid_list("sources", []) == ""
