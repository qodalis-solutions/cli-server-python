"""Choices for flow step inputs, parameters and page filters (spec 3c): the step catalog's ``choices`` and ``secrets``, the jobs kinds, ``databases.query`` on the
default connection, and the providers of flows, jobs, reports, messaging and tasks.

Ported from cli-server-node ``src/__tests__/choices-in-flows.test.ts``."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace as NS
from typing import Any, Optional

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import CliDatabasesBuilder, CliMigrationDatabaseOptions, sqlite_connection
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_flows.plugin_steps import plugin_steps_from_services
from qodalis_cli_messaging import TemplateDefault
from qodalis_cli_server_abstractions import parameters_to_schema, validate_parameters
from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest, cli_config_context
from qodalis_cli_server_abstractions.config.config_types import CliConfigCaller

from .jobs_helpers import start_jobs
from .messaging_helpers import FakeProvider, build as build_messaging
from .reports_helpers import ADMIN, EVERYTHING, build_plugin, client_of, sample_report
from .tasks_api_helpers import make_project, make_task, world

EMPTY = ([], 0)


def as_(permissions: list[str], **who: Any) -> Any:
    return cli_config_context(CliConfigCaller(user_name=who.pop("user_name", "tester"), permissions=tuple(permissions), **who), "api")


async def ask(cli: Any, id_: str, permissions: list[str], params: Optional[dict] = None, q: Optional[str] = None, **who: Any) -> tuple[list[dict], int]:
    items, total = await cli.builder.choices.list(id_, CliConfigChoiceRequest(q=q, params=params or {}, caller=as_(permissions, **who)))
    return [i.to_dict() for i in items], total


def values(items: list[dict]) -> list[str]:
    return [i["value"] for i in items]


class TestTheStepCatalog:
    async def test_steps_carry_secrets_true_where_they_declare_it_and_choices_in_the_schemas(self):
        h = await start_jobs(flows=True, messaging=True)
        try:
            steps = h.flows.service.step_catalog(SYSTEM_CALLER)
            by_type = {s["type"]: s for s in steps}
            for t in ("action.http", "action.command", "messaging.send"):
                assert by_type[t].get("secrets") is True, t
            for t in ("control.if", "trigger.event", "jobs.trigger"):
                assert "secrets" not in by_type[t], t

            def prop(t: str, k: str) -> dict:
                return by_type[t]["configSchema"]["properties"][k]

            assert prop("trigger.event", "event")["format"] == "event-type"
            assert prop("trigger.event", "event")["choices"] == {"provider": "event-types", "allowCustom": True}
            assert prop("trigger.schedule", "timeZone")["choices"]["provider"] == "time-zones"
            assert prop("control.subflow", "flow")["choices"] == {"provider": "flows"}
            assert prop("control.waitForEvent", "event")["choices"]["provider"] == "event-types"
            assert prop("action.publishEvent", "event")["choices"]["provider"] == "event-types"
            assert prop("action.notify", "requiredPermission")["choices"] == {"provider": "permissions", "allowCustom": True}
            assert prop("jobs.trigger", "job")["choices"] == {"provider": "jobs"}
            assert prop("messaging.send", "template")["choices"]["provider"] == "messaging.templates"
            assert prop("cache.invalidate", "namespace")["choices"] == {"provider": "flows.cache-namespaces"}
        finally:
            await h.dispose()

    async def test_the_jobs_kinds_carry_secrets_for_command_http_and_the_secret_reading_steps_format_keywords_stay(self):
        h = await start_jobs(flows=True, messaging=True)
        try:
            kinds = {k["type"]: k for k in h.jobs.definitions.kinds()}
            for t in ("command", "http", "messaging.send"):
                assert kinds[t].get("secrets") is True, t
            assert "secrets" not in kinds["jobs.trigger"]
            job = kinds["jobs.trigger"]["configSchema"]["properties"]["job"]
            assert job["format"] == "job" and job["choices"] == {"provider": "jobs"}
        finally:
            await h.dispose()

    async def test_without_the_flows_plugin_the_jobs_kinds_carry_no_secrets(self):
        h = await start_jobs()
        try:
            assert all("secrets" not in k for k in h.jobs.definitions.kinds())
        finally:
            await h.dispose()


class TestSelectParametersWithChoices:
    def test_a_select_parameter_may_name_a_provider_not_both_options_and_a_provider_the_schema_carries_it(self):
        defs = [{"name": "host", "type": "select", "choices": {"provider": "docker.hosts"}}]
        assert validate_parameters(defs) == []
        schema = parameters_to_schema(defs)["properties"]["host"]
        assert schema["type"] == "string" and schema["choices"] == {"provider": "docker.hosts"}
        assert validate_parameters([{"name": "x", "type": "select", "options": ["a"], "choices": {"provider": "jobs"}}])
        assert validate_parameters([{"name": "x", "type": "string", "choices": {"provider": "jobs"}}])


class TestDatabasesQueryOnTheDefaultConnection:
    async def test_an_empty_connection_runs_on_the_default_sql_connection_none_is_unknown_database_the_input_declares_the_connections_provider(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.executescript("CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1), (2);")
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        cli.mount_plugin(CliDatabasesBuilder().add_database("main", CliMigrationDatabaseOptions(sqlite_connection(db))).set_console_dir(False).build())
        flows = CliFlowsBuilder().use_memory().set_console_dir(False).set_plugin_steps(plugin_steps_from_services(cli.builder.plugin_services)).build()
        cli.mount_plugin(flows)
        try:
            entry = next(e for e in flows.service.step_catalog(SYSTEM_CALLER) if e["type"] == "databases.query")
            assert entry["secrets"] is True
            assert entry["configSchema"]["properties"]["connection"]["choices"] == {"provider": "connections", "params": {"kind": "sql"}}
            assert entry["configSchema"]["required"] == ["sql"]
            step = flows.registry.get("databases.query")

            async def run(connection: str) -> Any:
                ctx = NS(config={"connection": connection, "sql": "SELECT id FROM t ORDER BY id"}, caller=NS(permissions=["databases:query"], user_name="x", user_id="u"),
                         flow=NS(id="f", name="f"), run_id="r", node_id="n", visit=1)
                return await step.execute(ctx)

            assert (await run("")).output["rows"] == [{"id": 1}, {"id": 2}]
            assert (await run("main")).output["rowCount"] == 2
            try:
                await run("nope")
                raise AssertionError("expected unknown database")
            except Exception as err:  # noqa: BLE001
                assert "unknown database: nope" in str(err)
        finally:
            await flows.dispose()
            db.close()

    async def test_no_default_sql_connection_says_so(self):
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        cli.mount_plugin(CliDatabasesBuilder().set_console_dir(False).build())
        flows = CliFlowsBuilder().use_memory().set_console_dir(False).set_plugin_steps(plugin_steps_from_services(cli.builder.plugin_services)).build()
        cli.mount_plugin(flows)
        try:
            step = flows.registry.get("databases.query")
            ctx = NS(config={"connection": "", "sql": "SELECT 1"}, caller=NS(permissions=["databases:query"], user_name="x", user_id="u"), flow=NS(id="f", name="f"), run_id="r", node_id="n", visit=1)
            try:
                await step.execute(ctx)
                raise AssertionError("expected an error")
            except Exception as err:  # noqa: BLE001
                assert "unknown database: no default SQL connection" in str(err)
        finally:
            await flows.dispose()


class TestFlowsJobsReportsMessagingProviders:
    async def test_flows_by_name_for_flows_read_cache_namespaces_has_flows_steps_and_the_option(self):
        h = await start_jobs(flows=True, flows_configure=lambda b, hh: b.set_settings(lambda: {"cacheNamespaces": ["billing.rates"]}))
        try:
            manual = {"id": "trigger", "type": "trigger.manual", "config": {}}
            definition = {"schema": 1, "nodes": [manual, {"id": "done", "type": "control.end", "config": {}}], "edges": [{"id": "e", "from": "trigger", "to": "done", "port": "out"}]}
            await h.flows.service.create(SYSTEM_CALLER, {"name": "welcome-mail", "title": "Welcome mail", "definition": definition})
            await h.flows.service.create(SYSTEM_CALLER, {"name": "cleanup", "definition": definition})
            items, _ = await ask(h.cli, "flows", ["flows:read"])
            assert values(items) == ["cleanup", "welcome-mail"]
            assert next(i for i in items if i["value"] == "welcome-mail")["label"] == "Welcome mail"
            assert values((await ask(h.cli, "flows", ["flows:read"], q="wel"))[0]) == ["welcome-mail"]
            assert await ask(h.cli, "flows", ["commands:execute"]) == EMPTY
            assert values((await ask(h.cli, "flows.cache-namespaces", ["flows:edit"]))[0]) == ["flows.steps", "billing.rates"]
            assert await ask(h.cli, "flows.cache-namespaces", ["commands:execute"]) == EMPTY
        finally:
            await h.dispose()

    async def test_jobs_by_id_with_the_name_as_label_for_jobs_read(self):
        h = await start_jobs()
        try:
            items, _ = await ask(h.cli, "jobs", ["jobs:read"])
            assert items == [] or all("value" in i for i in items)
            from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob

            class Nightly(ICliJob):
                async def execute_async(self, context: Any) -> None:
                    return None

            job_id = h.scheduler.register(Nightly(), CliJobOptions(name="Nightly sync", interval="1h"))
            items, _ = await ask(h.cli, "jobs", ["jobs:read"])
            mine = next(i for i in items if i["value"] == job_id)
            assert mine["label"] == "Nightly sync" and mine["description"] == job_id
            assert await ask(h.cli, "jobs", ["commands:execute"]) == EMPTY
        finally:
            await h.dispose()

    async def test_reports_by_id_with_the_title_reports_formats_lists_csv(self, tmp_path):
        built = build_plugin(str(tmp_path))
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        cli.mount_plugin(built.plugin)
        client = client_of(built.plugin, headers=EVERYTHING)
        await client.__aenter__()
        try:
            assert (await client.post(ADMIN, json=sample_report())).status_code == 201
            items, _ = await ask(cli, "reports", ["reports:read"])
            assert items[0]["value"] == "sales" and items[0]["label"] == "Sales" and items[0]["group"] == "Finance"
            assert "csv" in values((await ask(cli, "reports.formats", ["reports:read"]))[0])
            assert await ask(cli, "reports", ["commands:execute"]) == EMPTY
        finally:
            await client.__aexit__(None, None, None)
            built.plugin.dispose()

    async def test_messaging_templates_and_channels_for_messaging_send(self):
        plugin = build_messaging("memory", None, FakeProvider("fake", ("email",)))
        plugin.service.register_template(TemplateDefault(key="welcome", channel="email", text="Hello", subject="Hi"))
        plugin.service.register_template(TemplateDefault(key="alert", channel="sms", text="Alert"))
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        cli.mount_plugin(plugin)
        try:
            templates, _ = await ask(cli, "messaging.templates", ["messaging:send"])
            assert values(templates) == ["alert", "welcome"]
            assert templates[1]["description"] == "email"
            channels, _ = await ask(cli, "messaging.channels", ["messaging:send"])
            assert values(channels) == ["email", "sms", "push", "chat"]
            assert channels[0]["description"] == "fake" and channels[1]["badge"] == "no provider"
            assert await ask(cli, "messaging.templates", ["commands:execute"]) == EMPTY
        finally:
            await plugin.dispose()


class TestTasksProviders:
    USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "nobody": ["commands:execute"]}

    async def _ask(self, w: Any, id_: str, who: str, params: Optional[dict] = None, q: Optional[str] = None) -> list[dict]:
        items, _ = await ask(w.cli, id_, ["tasks:use"], params, q, user_id=w.ids[who], user_name=who)
        return items

    def _team(self, w: Any) -> None:
        make_project(w, "ann", key="RB", name="RateBell", private=True)
        make_project(w, "bob", key="WEB", name="Website")
        make_task(w, "ann", "RB", title="Fix the bell")

    def test_projects_lists_the_keys_the_caller_sees_a_private_project_only_to_its_members(self):
        with world(users=self.USERS) as w:
            self._team(w)
            run = lambda *a: w.run(self._ask(w, *a))  # noqa: E731
            assert sorted(values(run("tasks.projects", "ann"))) == ["RB", "WEB"]
            assert values(run("tasks.projects", "bob")) == ["WEB"]
            assert w.run(ask(w.cli, "tasks.projects", ["commands:execute"])) == EMPTY
            assert values(run("tasks.projects", "ann", None, "bell")) == ["RB"]

    def test_statuses_labels_people_and_tasks_take_the_project_a_project_the_caller_cannot_see_or_none_is_an_empty_list(self):
        with world(users=self.USERS) as w:
            self._team(w)
            run = lambda *a: w.run(self._ask(w, *a))  # noqa: E731
            assert {"To do", "Done"} <= set(values(run("tasks.statuses", "ann", {"project": "RB"})))
            assert run("tasks.statuses", "bob", {"project": "RB"}) == []
            assert run("tasks.statuses", "ann") == []
            assert run("tasks.labels", "ann", {"project": "RB"}) == []
            assert w.ids["ann"] in values(run("tasks.people", "ann", {"project": "RB"}))
            assert values(run("tasks.tasks", "ann", {"project": "RB"})) == ["RB-1"]
            assert run("tasks.tasks", "bob", {"project": "RB"}) == []
