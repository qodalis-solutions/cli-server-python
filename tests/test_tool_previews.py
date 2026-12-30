"""Previews of existing tools (spec section 9): the dry run of the tools that save something (flows, custom actions, reports, jobs, messaging, config).  A
preview changes nothing, shows no secret value and never raises; the person sees it, not the model.  Ported from the Node ``tool-previews.test.ts`` (the
data query classes are in ``test_data_query_classes.py``)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server_abstractions import register_secret_redaction
from qodalis_server_abstractions.secrets import QD_SECRET_REFERENCE_REFUSAL

from qodalis_server_messaging import SYSTEM_CALLER as ROOT_CALLER

from .flows_api_helpers import rig

ROOT = McpCallContext(auth=SimpleNamespace(user_id="root", user_name="root", permissions=["*"]))


def user(*permissions: str) -> McpCallContext:
    return McpCallContext(auth=SimpleNamespace(user_id="u", user_name="ann", permissions=list(permissions)))


def tool_of(tools: list[Any], name: str) -> Any:
    found = next((t for t in tools if t.name == name), None)
    assert found is not None, f"no tool {name}"
    return found


def callouts(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [b for b in blocks if b["type"] == "callout"]


def diffs(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [b for b in blocks if b["type"] == "diff"]


def everything(blocks: Any) -> str:
    return json.dumps(blocks)


class Run:
    """Runs a tool's call or preview on the event loop of the server a test client runs."""

    def __init__(self, client: Any, tools: list[Any], context: McpCallContext = ROOT) -> None:
        self.client, self.tools, self.context = client, tools, context

    def call(self, name: str, args: dict[str, Any], context: McpCallContext | None = None) -> Any:
        return self.client.portal.call(lambda: tool_of(self.tools, name).call(args, context or self.context))

    def preview(self, name: str, args: dict[str, Any], context: McpCallContext | None = None) -> list[dict[str, Any]]:
        tool = tool_of(self.tools, name)
        assert callable(tool.preview), f"{name} has a preview"
        return self.client.portal.call(lambda: tool.preview(args, context or self.context))["blocks"]


def flow_yaml(greeting: str) -> str:
    return f"name: hello\ntitle: Hello\ntrigger:\n  type: manual\nsteps:\n  - id: done\n    type: end\n    output:\n      greeting: {greeting}\n"


def webhook(secret: str) -> dict[str, Any]:
    return {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.webhook", "config": {"secret": f"{{{{ secrets.{secret} }}}}"}}, {"id": "e", "type": "control.end", "config": {}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "e", "port": "out"}]}


# -- flows ------------------------------------------------------------------------------------------------------------------------------


def flows_run(**kwargs: Any) -> Any:
    from contextlib import contextmanager

    @contextmanager
    def make() -> Any:
        with rig(mcp=True, **kwargs) as r:
            yield r, Run(r.client, r.flows.mcp_providers[0].get_tools(ROOT))

    return make()


def test_flows_save_draft_a_new_flow_shows_the_check_and_the_whole_yaml_as_added_and_nothing_is_saved() -> None:
    with flows_run() as (_, run):
        blocks = run.preview("flows_save_draft", {"name": "hello", "yaml": flow_yaml("hi")})
        assert callouts(blocks)[0]["tone"] != "danger"
        assert len(diffs(blocks)) == 1
        assert "+name: hello" in diffs(blocks)[0]["value"]
        assert run.call("flows_get", {"name": "hello"}).is_error is True


def test_flows_save_draft_errors_of_the_yaml_come_back_as_an_error_callout_with_no_draft_saved() -> None:
    with flows_run() as (_, run):
        blocks = run.preview("flows_save_draft", {"name": "hello", "yaml": "name: hello\nnodes: [\n"})
        assert any(c["tone"] == "danger" for c in callouts(blocks))
        assert run.call("flows_get", {"name": "hello"}).is_error is True


def test_flows_save_draft_an_existing_flow_is_diffed_against_its_current_draft_and_the_draft_stays() -> None:
    import re

    with flows_run() as (_, run):
        assert run.call("flows_save_draft", {"name": "hello", "yaml": flow_yaml("hi")}).is_error is False
        before = run.call("flows_export", {"name": "hello"}).text
        blocks = run.preview("flows_save_draft", {"name": "hello", "yaml": flow_yaml("bye"), "expectedRevision": 1})
        value = diffs(blocks)[0]["value"]
        assert re.search(r"^-\s+greeting: hi$", value, re.M)
        assert re.search(r"^\+\s+greeting: bye$", value, re.M)
        assert run.call("flows_export", {"name": "hello"}).text == before


def test_flows_save_draft_a_stale_expected_revision_is_an_error_callout() -> None:
    with flows_run() as (_, run):
        run.call("flows_save_draft", {"name": "hello", "yaml": flow_yaml("hi")})
        blocks = run.preview("flows_save_draft", {"name": "hello", "yaml": flow_yaml("bye"), "expectedRevision": 99})
        assert any(c["tone"] == "danger" for c in callouts(blocks))


def test_flows_publish_the_draft_against_the_published_version_and_nothing_is_published() -> None:
    import re

    with flows_run() as (_, run):
        run.call("flows_save_draft", {"name": "hello", "yaml": flow_yaml("hi")})
        # Before the first publication everything is new
        first = run.preview("flows_publish", {"name": "hello"})
        assert "+name: hello" in diffs(first)[0]["value"]
        assert run.call("flows_get", {"name": "hello"}).structured["publishedVersion"] is None
        assert run.call("flows_publish", {"name": "hello"}).is_error is False
        run.call("flows_save_draft", {"name": "hello", "yaml": flow_yaml("bye"), "expectedRevision": 1})
        blocks = run.preview("flows_publish", {"name": "hello"})
        assert re.search(r"^-\s+greeting: hi$", diffs(blocks)[0]["value"], re.M)
        assert re.search(r"^\+\s+greeting: bye$", diffs(blocks)[0]["value"], re.M)
        assert run.call("flows_get", {"name": "hello"}).structured["publishedVersion"] == 1


def test_flows_publish_an_unknown_flow_is_an_error_callout() -> None:
    with flows_run() as (_, run):
        assert callouts(run.preview("flows_publish", {"name": "nope"}))[0]["tone"] == "danger"


def test_flows_action_save_the_check_and_a_diff_of_the_definition_and_nothing_is_saved() -> None:
    with flows_run() as (_, run):
        action = "name: shout\ntitle: Shout\nrun:\n  type: command\n  commands:\n    - echo hi\n"
        blocks = run.preview("flows_action_save", {"yaml": action})
        assert len(callouts(blocks)) > 0
        assert run.call("flows_action_get", {"name": "shout"}).is_error is True
        broken = run.preview("flows_action_save", {"yaml": "name: ["})
        assert any(c["tone"] == "danger" for c in callouts(broken))


# -- previews refuse what the call refuses ------------------------------------------------------------------------------------------------


def danger_of(run: Run, name: str, args: dict[str, Any], context: McpCallContext) -> list[dict[str, Any]]:
    return [c for c in callouts(run.preview(name, args, context)) if c["tone"] == "danger"]


def test_flows_save_draft_a_secret_the_caller_may_not_use_is_refused_by_the_preview_as_by_the_call() -> None:
    def configure(builder: Any) -> None:
        builder.set_secret_use(lambda: (lambda caller, name: name == "open"))

    with rig(mcp=True, configure=configure) as r:
        run = Run(r.client, r.flows.mcp_providers[0].get_tools(ROOT))
        ctx = user("flows:read", "flows:edit")
        args = {"name": "sneaky", "definition": webhook("hidden")}
        assert run.call("flows_save_draft", args, ctx).is_error is True
        assert len(danger_of(run, "flows_save_draft", args, ctx)) == 1
        assert run.call("flows_save_draft", {"name": "fine", "definition": webhook("open")}, ctx).is_error is False
        assert danger_of(run, "flows_save_draft", {"name": "fine2", "definition": webhook("open")}, ctx) == []
        assert QD_SECRET_REFERENCE_REFUSAL in danger_of(run, "flows_save_draft", args, ctx)[0]["value"]


def test_flows_publish_a_guard_of_another_plugin_that_refuses_publishing_is_refused_by_the_preview_too() -> None:
    with rig(mcp=True) as r:
        run = Run(r.client, r.flows.mcp_providers[0].get_tools(ROOT))
        ctx = user("flows:read", "flows:edit", "flows:publish")
        assert run.call("flows_save_draft", {"name": "hello", "yaml": flow_yaml("hi")}, ctx).is_error is False
        assert danger_of(run, "flows_publish", {"name": "hello"}, ctx) == []

        class Refuse:
            async def can_publish(self, *args: Any, **kwargs: Any) -> Any:
                return {"message": "not on a Friday"}

        r.cli.builder.plugin_services.set("flows.guards:test", Refuse())
        assert run.call("flows_publish", {"name": "hello"}, ctx).is_error is True
        assert "not on a Friday" in " ".join(c["value"] for c in danger_of(run, "flows_publish", {"name": "hello"}, ctx))


def test_flows_action_save_an_action_that_lists_a_permission_the_caller_lacks_is_refused_by_the_preview_too() -> None:
    with rig(mcp=True) as r:
        run = Run(r.client, r.flows.mcp_providers[0].get_tools(ROOT))
        definition = {"name": "shout", "title": "Shout", "permissions": ["http:request"], "run": {"type": "command", "commands": ["echo hi"]}}
        ctx = user("flows:read", "flows:edit")
        called = run.call("flows_action_save", {"definition": definition}, ctx)
        danger = danger_of(run, "flows_action_save", {"definition": definition}, ctx)
        # Whatever the call says about this definition, the preview says the same: refused together or allowed together
        assert (len(danger) > 0) == called.is_error
        lacking = {**definition, "name": "shout2", "permissions": ["not:held"]}
        assert run.call("flows_action_save", {"definition": lacking}, ctx).is_error is True
        assert len(danger_of(run, "flows_action_save", {"definition": lacking}, ctx)) == 1


def test_a_flow_yaml_with_a_secret_reference_shows_the_reference_and_no_resolved_value() -> None:
    with flows_run() as (_, run):
        register_secret_redaction("resolved-secret-value-9")
        yaml = "name: hook\ntitle: Hook\ntrigger:\n  type: manual\nsteps:\n  - id: done\n    type: end\n    output:\n      token: secret://api-token\n"
        blocks = run.preview("flows_save_draft", {"name": "hook", "yaml": yaml})
        text = everything(blocks)
        assert "secret://api-token" in text
        assert "resolved-secret-value-9" not in text
        assert callouts(blocks)[0]["tone"] != "danger"


# -- reports ----------------------------------------------------------------------------------------------------------------------------


def reports_setup(tmp_path: Any) -> list[Any]:
    from qodalis_server_reports import QdReportsBuilder
    from qodalis_server_reports.mcp_tools import ReportsMcpToolProvider

    builder = QdReportsBuilder().files_dir(str(tmp_path)).link_secret("k").public_base_url("https://x.test")
    builder.add_data_source("app.rows", lambda p, c: {"columns": ["a", "b"], "rows": [[1, 2]]})
    return ReportsMcpToolProvider(builder.build().service).get_tools(McpCallContext())


def report(**over: Any) -> dict[str, Any]:
    d = {"id": "mine", "title": "Mine", "parameters": [], "blocks": [{"id": "t", "type": "table", "dataset": "d"}], "datasets": [{"id": "d", "source": {"provider": "code", "source": "app.rows"}}]}
    d.update(over)
    return d


async def apreview(tools: list[Any], name: str, args: dict[str, Any], context: McpCallContext | None = None) -> list[dict[str, Any]]:
    tool = tool_of(tools, name)
    assert callable(tool.preview), f"{name} has a preview"
    return (await tool.preview(args, context or ROOT))["blocks"]


async def acall(tools: list[Any], name: str, args: dict[str, Any], context: McpCallContext | None = None) -> Any:
    return await tool_of(tools, name).call(args, context or ROOT)


async def test_reports_create_the_compile_result_and_the_definition_as_added_and_nothing_is_saved(tmp_path: Any) -> None:
    tools = reports_setup(tmp_path)
    blocks = await apreview(tools, "reports_create", {"definition": report()})
    assert callouts(blocks)[0]["tone"] != "danger"
    assert '"id": "mine"' in diffs(blocks)[0]["value"]
    assert (await acall(tools, "reports_get", {"id": "mine"})).is_error is True


async def test_reports_create_a_definition_error_or_a_taken_id_is_an_error_callout_with_the_message(tmp_path: Any) -> None:
    import re

    tools = reports_setup(tmp_path)
    bad = await apreview(tools, "reports_create", {"definition": {"id": "x"}})
    assert any(c["tone"] == "danger" for c in callouts(bad))
    await acall(tools, "reports_create", {"definition": report()})
    taken = await apreview(tools, "reports_create", {"definition": report(title="Other")})
    assert any(c["tone"] == "danger" and re.search("taken", c["value"]) for c in callouts(taken))


async def test_reports_update_the_definition_against_the_saved_one_and_the_saved_one_stays(tmp_path: Any) -> None:
    tools = reports_setup(tmp_path)
    created = (await acall(tools, "reports_create", {"definition": report()})).structured
    blocks = await apreview(tools, "reports_update", {"id": "mine", "definition": report(title="Renamed", version=created["version"])})
    value = diffs(blocks)[0]["value"]
    assert '-  "title": "Mine"' in value
    assert '+  "title": "Renamed"' in value
    assert (await acall(tools, "reports_get", {"id": "mine"})).structured["title"] == "Mine"
    stale = await apreview(tools, "reports_update", {"id": "mine", "definition": report(title="Renamed", version=99)})
    assert any(c["tone"] == "danger" for c in callouts(stale))
    missing = await apreview(tools, "reports_update", {"id": "nope", "definition": report(id="nope")})
    assert any(c["tone"] == "danger" for c in callouts(missing))


async def test_a_caller_without_reports_write_gets_the_permission_error_as_a_callout(tmp_path: Any) -> None:
    tools = reports_setup(tmp_path)
    reader = McpCallContext(auth=SimpleNamespace(user_id="u", user_name="u", permissions=["reports:read"], can=lambda p: p == "reports:read"))
    blocks = await apreview(tools, "reports_create", {"definition": report()}, reader)
    assert callouts(blocks)[0]["tone"] == "danger"


# -- jobs -------------------------------------------------------------------------------------------------------------------------------


def job_yaml(command: str) -> str:
    return f"name: greet\ntitle: Greet\npermissions:\n  - commands:execute\nrun:\n  type: command\n  commands:\n    - {command}\n"


def test_jobs_definitions_save_the_check_and_a_yaml_diff_against_the_saved_job_and_nothing_is_saved() -> None:
    import re

    from qodalis_server_jobs.definitions.mcp import JobDefinitionsMcpToolProvider

    from .jobs_helpers import jobs_rig

    with jobs_rig(flows=True, mcp=True) as r:
        run = Run(r.client, JobDefinitionsMcpToolProvider(r.jobs.definitions).get_tools(ROOT))
        fresh = run.preview("jobs_definitions_save", {"yaml": job_yaml("echo hi")})
        assert callouts(fresh)[0]["tone"] != "danger"
        assert "+name: greet" in diffs(fresh)[0]["value"]
        assert run.call("jobs_definitions_get", {"name": "greet"}).is_error is True
        assert run.call("jobs_definitions_save", {"yaml": job_yaml("echo hi")}).is_error is False
        changed = run.preview("jobs_definitions_save", {"yaml": job_yaml("echo bye")})
        assert re.search(r"^-\s+- echo hi$", diffs(changed)[0]["value"], re.M) or re.search(r"^-\s+commands: \[echo hi\]$", diffs(changed)[0]["value"], re.M)
        assert re.search(r"^\+\s+- echo bye$", diffs(changed)[0]["value"], re.M) or re.search(r"^\+\s+commands: \[echo bye\]$", diffs(changed)[0]["value"], re.M)
        stored = run.call("jobs_definitions_get", {"name": "greet", "yaml": True}).structured
        assert "echo hi" in stored["yaml"]
        broken = run.preview("jobs_definitions_save", {"yaml": "name: ["})
        assert any(c["tone"] == "danger" for c in callouts(broken))


# -- messaging --------------------------------------------------------------------------------------------------------------------------


MESSAGING_ROOT = McpCallContext(auth=SimpleNamespace(user_id="root", user_name="root", permissions=["*"], can=lambda p: True))


async def messaging_setup(**options: Any) -> tuple[Any, list[Any]]:
    from qodalis_server_messaging import SYSTEM_CALLER  # noqa: F401
    from qodalis_server_messaging.mcp_tools import MessagingMcpToolProvider
    from qodalis_server_messaging.service import TemplateDefault

    from .messaging_helpers import FakeProvider, started

    fake = FakeProvider()
    plugin = await started("memory", None, fake, **options)
    plugin.service.register_template(TemplateDefault("welcome", "email", "Hello {{name}}", "en", "Welcome {{name}}", "<b>Hello {{name}}</b>"))
    return plugin, MessagingMcpToolProvider(plugin.service).get_tools(McpCallContext())


MAIL = {"channel": "email", "to": ["Ana@Example.com"], "subject": "Hi", "text": "hello"}


async def test_messaging_send_shows_the_message_as_it_would_go_out_and_nothing_is_queued() -> None:
    plugin, tools = await messaging_setup()
    blocks = await apreview(tools, "messaging_send", MAIL, MESSAGING_ROOT)
    entries = {e["key"]: e["value"] for e in next(b for b in blocks if b["type"] == "key-value")["entries"]}
    assert entries["Channel"] == "email" and entries["To"] == "ana@example.com" and entries["Subject"] == "Hi" and entries["Priority"] == "normal"
    assert any(b["type"] == "code" and b["title"] == "Text" and b["value"] == "hello" for b in blocks)
    assert callouts(blocks)[-1]["tone"] == "info"
    assert (await plugin.service.list_messages(ROOT_CALLER, plugin.service.parse_query({})))["total"] == 0


async def test_messaging_send_a_template_is_rendered_and_an_unknown_one_is_an_error_callout() -> None:
    plugin, tools = await messaging_setup()
    blocks = await apreview(tools, "messaging_send", {"channel": "email", "to": ["a@b.co"], "template": "welcome", "data": {"name": "Ann"}}, MESSAGING_ROOT)
    entries = {e["key"]: e["value"] for e in next(b for b in blocks if b["type"] == "key-value")["entries"]}
    assert entries["Subject"] == "Welcome Ann" and entries["Template"] == "welcome"
    assert any(b["type"] == "code" and b["language"] == "html" and "Hello Ann" in b["value"] for b in blocks)
    bad = await apreview(tools, "messaging_send", {"channel": "email", "to": ["a@b.co"], "template": "nope"}, MESSAGING_ROOT)
    assert callouts(bad)[0]["tone"] == "danger" and "unknown template" in callouts(bad)[0]["value"]


async def test_messaging_send_a_bad_input_is_refused_like_the_call_and_the_call_refuses_the_same() -> None:
    plugin, tools = await messaging_setup()
    for bad in ({**MAIL, "idempotencyKey": "a#b"}, {**MAIL, "tags": ["x"] * 21}, {**MAIL, "provider": 5}, {**MAIL, "to": ["not-an-address"]}, {**MAIL, "channel": "fax"}, {**MAIL, "subject": None}):
        blocks = await apreview(tools, "messaging_send", bad, MESSAGING_ROOT)
        assert callouts(blocks)[0]["tone"] == "danger", bad
        assert (await acall(tools, "messaging_send", bad, MESSAGING_ROOT)).is_error is True, bad


async def test_messaging_send_a_repeated_idempotency_key_says_already_sent_and_a_dropped_recipient_is_listed() -> None:
    plugin, tools = await messaging_setup()
    first = await acall(tools, "messaging_send", {**MAIL, "idempotencyKey": "k1"}, MESSAGING_ROOT)
    again = await apreview(tools, "messaging_send", {**MAIL, "idempotencyKey": "k1"}, MESSAGING_ROOT)
    assert callouts(again)[0]["title"] == "Already sent" and first.structured["id"] in callouts(again)[0]["value"]
    assert [b["type"] for b in again] == ["callout"]
    from qodalis_server_messaging import SYSTEM_CALLER

    await plugin.service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "bounced@example.com", "reason": "bounce"})
    blocks = await apreview(tools, "messaging_send", {**MAIL, "to": ["ana@example.com", "bounced@example.com"]}, MESSAGING_ROOT)
    dropped = next(c for c in callouts(blocks) if c.get("title") == "Would not be sent to")
    assert "suppressed (bounce)" in dropped["value"] and "bounced@example.com" not in dropped["value"]
    # the preview queued nothing: only the one real send is in the log
    assert (await plugin.service.list_messages(SYSTEM_CALLER, plugin.service.parse_query({})))["total"] == 1


async def test_messaging_send_a_secret_in_the_text_is_masked_and_a_caller_without_messaging_send_gets_a_danger_callout() -> None:
    from qodalis_server_abstractions.secrets import register_secret_redaction

    register_secret_redaction("hunter2-preview-secret")
    plugin, tools = await messaging_setup()
    blocks = await apreview(tools, "messaging_send", {**MAIL, "text": "pw hunter2-preview-secret"}, MESSAGING_ROOT)
    assert "hunter2-preview-secret" not in everything(blocks)
    reader = McpCallContext(auth=SimpleNamespace(user_id="u", user_name="u", permissions=["messaging:read"], can=lambda p: p == "messaging:read"))
    refused = await apreview(tools, "messaging_send", MAIL, reader)
    assert callouts(refused)[0]["tone"] == "danger"


async def test_messaging_send_a_key_older_than_24_hours_is_not_released_by_a_preview() -> None:
    plugin, tools = await messaging_setup()
    store = plugin.service.store
    released: list[Any] = []
    original = store.release_idempotency_keys

    async def spy(*args: Any, **kwargs: Any) -> Any:
        released.append(args)
        return await original(*args, **kwargs)

    store.release_idempotency_keys = spy
    await apreview(tools, "messaging_send", {**MAIL, "idempotencyKey": "fresh"}, MESSAGING_ROOT)
    assert released == []


# -- config -----------------------------------------------------------------------------------------------------------------------------


def config_tools(**options: Any) -> tuple[Any, list[Any]]:
    from qodalis_server import QdServerOptions, create_qd_server
    from qodalis_server.mcp.config_tools import ConfigMcpToolProvider
    from qodalis_server_abstractions.config import QdConfigSectionDefinition, QdConfigSettingDefinition, QdStoredConfigProvider

    provider = QdStoredConfigProvider(id="app", title="App", sections=[QdConfigSectionDefinition(id="main", settings=[
        QdConfigSettingDefinition(key="limit", type="number", default=5),
        QdConfigSettingDefinition(key="apiKey", type="secret"),
        QdConfigSettingDefinition(key="port", type="number", default=80, requires_restart=True),
        QdConfigSettingDefinition(key="fixed", type="string", default="x", mutable=False),
    ])])
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True, configure=lambda b: b.add_config_provider(provider), **options))
    return cli, ConfigMcpToolProvider(cli.builder.config).get_tools(McpCallContext())


async def test_config_set_old_and_new_values_a_secret_as_the_mask_on_both_sides_and_nothing_changes() -> None:
    cli, tools = config_tools()
    ctx = McpCallContext()
    assert (await acall(tools, "config_set", {"provider": "app", "section": "main", "changes": {"limit": 3, "apiKey": "first-secret-value-1"}}, ctx)).is_error is False
    blocks = await apreview(tools, "config_set", {"provider": "app", "section": "main", "changes": {"limit": 7, "apiKey": "second-secret-value-2"}}, ctx)
    text = everything(blocks)
    assert "first-secret-value-1" not in text and "second-secret-value-2" not in text
    table = next(b for b in blocks if b["type"] == "table")
    row = lambda key: next(r for r in table["rows"] if str(r[0]).endswith(key))  # noqa: E731
    assert row("limit")[1:3] == ["3", "7"]
    assert row("apiKey")[1:3] == ["***", "***"]
    reset = next(b for b in await apreview(tools, "config_set", {"provider": "app", "section": "main", "changes": {"limit": None, "apiKey": None}}, ctx) if b["type"] == "table")
    assert next(r for r in reset["rows"] if str(r[0]).endswith("limit"))[1:3] == ["3", "5 (default)"]
    assert next(r for r in reset["rows"] if str(r[0]).endswith("apiKey"))[1:3] == ["***", "(cleared)"]
    got = (await acall(tools, "config_get", {"provider": "app", "section": "main", "key": "limit"}, ctx)).structured
    assert got["entry"]["value"] == 3


async def test_config_set_a_restart_callout_and_errors_as_danger_callouts() -> None:
    cli, tools = config_tools()
    ctx = McpCallContext()
    restart = await apreview(tools, "config_set", {"provider": "app", "section": "main", "changes": {"port": 81}}, ctx)
    assert callouts(restart)[0]["title"] == "Restart required"
    for changes in ({"nope": 1}, {"fixed": "y"}):
        assert callouts(await apreview(tools, "config_set", {"provider": "app", "section": "main", "changes": changes}, ctx))[0]["tone"] == "danger"
    assert callouts(await apreview(tools, "config_set", {"provider": "zzz", "section": "main", "changes": {"limit": 1}}, ctx))[0]["tone"] == "danger"
    assert callouts(await apreview(tools, "config_set", {"provider": "app", "section": "zzz", "changes": {"limit": 1}}, ctx))[0]["tone"] == "danger"
    stale = await apreview(tools, "config_set", {"provider": "app", "section": "main", "version": "not-the-version", "changes": {"limit": 1}}, ctx)
    assert callouts(stale)[0]["tone"] == "danger"


async def test_config_set_a_server_that_refuses_anonymous_writes_refuses_the_preview_too() -> None:
    from qodalis_server import QdServerOptions, create_qd_server
    from qodalis_server.mcp.config_tools import ConfigMcpToolProvider

    cli = create_qd_server(QdServerOptions())
    tools = ConfigMcpToolProvider(cli.builder.config).get_tools(McpCallContext())
    blocks = await apreview(tools, "config_set", {"provider": "mcp", "section": "main", "changes": {"x": 1}}, McpCallContext())
    assert callouts(blocks)[0]["tone"] == "danger" and "sign-in required" in callouts(blocks)[0]["value"]
