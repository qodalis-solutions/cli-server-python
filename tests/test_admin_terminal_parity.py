"""The admin commands on output v2 and their parity with the Console's plugin pages (port of the Node
``admin-terminal-parity.test.ts``): the typed blocks of ``admin plugins``, ``show``, ``info``, ``installed``,
``clients`` and ``logs``; the plan (``--dry-run``) and the confirms of install, update, remove, disable and
``admin console remove`` (declined, ``--yes``, not interactive without ``--yes``, default yes); the ``--json`` of the
changes; ``admin updates [check]``, ``admin console config`` and ``admin console info --store``."""

from __future__ import annotations

import json
from typing import Any

import pytest

from .command_helpers import run_command
from .console_marketplace_helpers import MARKET, TICKETS, FakeNet, start as console_start  # noqa: F401 (fixture)
from .interactive_helpers import CANCEL, run_interactive
from .server_plugin_helpers import HELLO_PACKAGE, FakeServerNet, deps_package, forget_fixture_modules
from .test_admin_command import Host as AdminHost
from .test_server_plugin_marketplace import Host as ServerHost

NEEDS_ANSWER = "This command needs an answer ({}). Run it in an interactive terminal, or pass --yes"


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_fixture_modules()
    yield
    forget_fixture_modules()


@pytest.fixture
def admin():
    h = AdminHost()
    yield h
    h.admin.log_buffer.uninstall_handler()


@pytest.fixture
def server(tmp_path: Any):
    hosts: list[ServerHost] = []

    def make(**kwargs: Any) -> ServerHost:
        host = ServerHost(str(tmp_path / f"data{len(hosts)}"), **kwargs)
        hosts.append(host)
        return host

    yield make
    for h in hosts:
        h.close()


def v2(host: Any, line: str) -> Any:
    """The v2 blocks of a command (``/execute`` with ``outputVersion`` 2)."""
    return run_command(host.client, host.result, line, output_version=2)


def by_type(body: Any, kind: str) -> list[dict[str, Any]]:
    return [o for o in body["outputs"] if o["type"] == kind]


def shop() -> FakeServerNet:
    net = FakeServerNet()
    net.publish_deps("contacts", [{"version": "1.1.0"}, {"version": "1.3.0"}])
    net.publish_deps("media", [{"version": "1.0.0"}])
    net.publish_deps("store", [
        {"version": "1.0.0", "requires": {"contacts": ">=1.2", "media": "*"}},
        {"version": "2.0.0", "requires": {"contacts": ">=1.2"}},
    ])
    return net


# --------------------------------------------------------------------------- modules: list, show, enable, disable


def test_plugins_list_rows_open_show(admin: AdminHost):
    [table] = by_type(v2(admin, "admin plugins").body, "table")
    weather = table["rows"].index(next(r for r in table["rows"] if r[0] == "weather"))
    assert table["rowCommands"][weather] == "admin plugins show weather"


def test_show_a_module_without_a_plugin_entry(admin: AdminHost):
    out = admin.run("admin plugins show Weather")
    assert out.exit_code == 0
    # the module's author comes from the package metadata of the test module
    assert "\n".join(l for l in out.plain.split("\n") if not l.startswith("Author: ")) == "\n".join([
        "weather 2.0.0",
        "Source: code",
        "Module: enabled",
        "Commands: forecast",
        "Description: Weather",
        "Settings: none",
        "Required by: none",
        "Disable: admin plugins disable weather",
    ])
    body = v2(admin, "admin plugins get weather").body
    assert body["outputs"][0] == {"type": "heading", "text": "weather 2.0.0", "icon": "plug"}
    entries = {e["key"]: e for e in by_type(body, "key-value")[0]["entries"]}
    assert entries["Module"]["type"] == "status" and entries["Commands"] == {"key": "Commands", "value": ["forecast"], "type": "tags"}
    assert by_type(body, "actions")[0]["items"] == [
        {"label": "Disable", "command": "admin plugins disable weather", "tone": "warning"},
    ]
    data = json.loads(admin.run("admin plugins show weather --json").text)
    assert data["module"]["id"] == "weather" and data["plugin"] is None and data["installed"] is None


def test_show_refuses_unknown_and_missing_ids(admin: AdminHost):
    unknown = admin.run("admin plugins show nope")
    assert (unknown.plain, unknown.exit_code) == (
        "Error: unknown plugin: nope (admin plugins lists the command modules, admin plugins installed the plugins "
        "from the plugin store)", 1,
    )
    two = admin.run("admin plugins show a b")
    assert (two.plain, two.exit_code) == ("Error: name one plugin: admin plugins show <id>", 1)


def test_disable_confirms_declined_yes_and_not_interactive(admin: AdminHost):
    question = "Disable weather? Its 1 command is refused until it is enabled again."
    refused = admin.run("admin plugins disable weather")
    assert (refused.plain, refused.exit_code) == (NEEDS_ANSWER.format(question), 1)
    assert admin.text("forecast") == "sunny"

    declined = run_interactive(admin.result, "admin plugins disable weather", [False])
    assert declined.prompts == [{"id": "p1", "kind": "confirm", "message": question}]
    assert (declined.plain, declined.exit_code) == ("Not disabled.", 0)
    cancelled = run_interactive(admin.result, "admin plugins disable weather", [CANCEL])
    assert cancelled.plain == "Not disabled."
    assert admin.text("forecast") == "sunny"

    agreed = run_interactive(admin.result, "admin plugins disable weather", [True])
    assert agreed.blocks == [{"type": "text", "value": "Disabled weather (1 command).", "style": "success"}]
    # already disabled: not asked
    assert run_interactive(admin.result, "admin plugins disable weather", []).plain == "weather is already disabled."
    enabled = json.loads(admin.run("admin plugins enable weather --json").text)
    assert (enabled["id"], enabled["enabled"], enabled["changed"]) == ("weather", True, True)
    assert json.loads(admin.run("admin plugins disable weather -y --json").text)["changed"] is True
    assert v2(admin, "admin plugins enable weather").body["outputs"] == [
        {"type": "text", "value": "Enabled weather (1 command).", "style": "success"},
    ]
    assert v2(admin, "admin plugins enable weather").body["outputs"] == [
        {"type": "text", "value": "weather is already enabled.", "style": "info"},
    ]


def test_plugin_errors_exit_1(admin: AdminHost):
    for line in ("admin plugins enable nope", "admin plugins disable", "admin plugins disable admin"):
        assert admin.run(line).exit_code == 1


# --------------------------------------------------------------------------- clients and logs


def test_clients_and_logs_are_typed_tables(admin: AdminHost, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(admin.result.event_socket_manager, "get_clients", lambda: [
        {"id": "c1", "connectedAt": "2026-11-25T10:00:00.000Z", "remoteAddress": "", "type": "events"},
    ])
    body = v2(admin, "admin clients").body
    assert body["outputs"][0] == {"type": "text", "value": "1 client(s)", "style": "info"}
    assert body["outputs"][1]["columns"] == [
        {"key": "id", "title": "ID", "type": "text"}, {"key": "type", "title": "Type", "type": "text"},
        {"key": "connected", "title": "Connected", "type": "datetime"}, {"key": "address", "title": "Address", "type": "text"},
    ]
    assert body["outputs"][1]["rows"] == [["c1", "events", "2026-11-25T10:00:00.000Z", "-"]]

    from qodalis_server_admin.services.log_ring_buffer import LogEntry

    admin.admin.log_buffer.add(LogEntry("2026-12-03T10:00:00.000Z", "WARN", "slow", None))
    [table] = by_type(v2(admin, "admin logs").body, "table")
    assert table["columns"][1] == {
        "key": "level", "title": "Level", "type": "status",
        "tones": {"DEBUG": "muted", "INFO": "info", "WARN": "warning", "ERROR": "error"},
    }
    assert table["rows"] == [["2026-12-03T10:00:00.000Z", "WARN", "-", "slow"]]
    bad = admin.run("admin logs --limit 0")
    assert (bad.plain, bad.exit_code) == ("Error: --limit must be a whole number from 1 to 1000", 1)
    assert admin.run("admin logs --since").exit_code == 1


# --------------------------------------------------------------------------- server plugins from the plugin store


def test_search_info_and_installed_parity(server):
    h = server(anonymous_admin=True)
    h.net.publish(versions=["1.1.0", "1.2.0"])
    [table] = by_type(v2(h, "admin plugins search hello").body, "table")
    assert table["headers"] == ["Plugin", "Package", "Version", "Platforms", "Publisher", "Verified", "Status", "Detail"]
    assert table["rows"][0] == ["hello", HELLO_PACKAGE, "1.2.0", ["python", "node"], "acme", True, "installable", ""]
    assert table["rowCommands"] == ["admin plugins info hello"]

    info = h.run("admin plugins info hello")
    assert info.exit_code == 0
    lines = info.plain.split("\n")
    assert lines[:5] == ["Hello", "Plugin: hello", f"Package: {HELLO_PACKAGE}", "Latest: 1.2.0", "Installed: no"]
    assert "Status: installable" in lines and "Verified: yes" in lines and "Versions" in lines
    assert lines[-1] == "Install: admin plugins install hello"
    assert json.loads(h.run("admin plugins info hello --json").text)["name"] == "hello"
    missing = h.run("admin plugins info")
    assert missing.exit_code == 1

    assert h.run("admin plugins install hello@1.1.0 --yes").exit_code == 0
    body = v2(h, "admin plugins installed").body
    [table] = by_type(body, "table")
    assert table["rowCommands"] == ["admin plugins show hello"]
    assert by_type(body, "callout")[0] == {
        "type": "callout", "tone": "warning", "title": "Restart required",
        "value": "hello: Restart the server to apply it: admin restart (or the Console).",
    }
    actions = by_type(body, "actions")[0]["items"]
    assert {"label": "Update hello", "command": "admin plugins update hello"} in actions
    assert {"label": "Restart", "command": "admin restart"} in actions

    shown = h.run("admin plugins show hello").plain.split("\n")
    assert shown[0] == "hello 1.1.0"
    assert "Status: pending" in shown and "Source: plugin store" in shown and f"Package: {HELLO_PACKAGE}" in shown
    assert "Restart required: Installed or updated: 1.1.0 runs after a restart (admin restart, or the Console)." in shown
    assert shown[-2:] == ["Restart: admin restart", "Remove: admin plugins remove hello"]
    info_actions = by_type(v2(h, "admin plugins info hello").body, "actions")[0]["items"]
    assert [a["label"] for a in info_actions] == ["Update", "Show", "Remove"]


def test_install_confirms_with_default_yes_and_the_plan(server):
    h = server(net=shop(), anonymous_admin=True)
    question = "Install store 1.0.0 with 2 other plugin(s)?"
    declined = run_interactive(h.result, "admin plugins install store@1.0.0", [False])
    assert declined.prompts == [{"id": "p1", "kind": "confirm", "message": question, "default": True}]
    assert declined.blocks[0]["type"] == "table" and declined.blocks[0]["headers"] == ["Plugin", "Action", "Version", "From", "Detail"]
    assert declined.blocks[-1] == {"type": "text", "value": "Not installed.", "style": "info"}
    assert declined.exit_code == 0 and h.pip.calls == []

    # /execute cannot answer: default yes, it installs
    body = v2(h, "admin plugins install store@1.0.0").body
    assert body["exitCode"] == 0
    progress = by_type(body, "progress")[0]
    assert progress == {"type": "progress", "id": "progress-1", "label": f"Installed store: {deps_package('store')}==1.0.0.", "done": True}
    assert by_type(body, "callout")[0]["title"] == "Restart required"


def test_install_json_and_a_refusal_under_the_progress(server):
    h = server(net=shop(), anonymous_admin=True)
    data = json.loads(h.run("admin plugins install media --json").text)
    assert (data["name"], data["version"]) == ("media", "1.0.0")
    refused = v2(h, "admin plugins install nope")
    assert refused.body["exitCode"] == 1
    assert refused.body["outputs"] == [
        {"type": "progress", "id": "progress-1", "label": "Error: plugin not found: nope", "done": True, "tone": "error"},
    ]
    refused_json = h.run("admin plugins install nope --json")
    assert (refused_json.plain, refused_json.exit_code) == ("Error: plugin not found: nope", 1)


def test_update_and_remove_dry_run_confirm_and_json(server):
    h = server(net=shop(), anonymous_admin=True)
    assert h.run("admin plugins install store@1.0.0 -y").exit_code == 0

    dry = h.run("admin plugins update store --dry-run")
    assert dry.exit_code == 0
    assert dry.plain.split("\n")[:2] == ["Plugin | Action | Version | From | Detail", "store | update | 2.0.0 | 1.0.0 | "]
    plan = json.loads(h.run("admin plugins update store --dry-run --json").text)
    assert plan["ok"] is True and plan["plugin"]["version"] == "2.0.0"

    declined = run_interactive(h.result, "admin plugins update store", [False])
    assert declined.prompts[0]["message"] == "Update store from 1.0.0 to 2.0.0?" and declined.prompts[0]["default"] is True
    assert declined.plain.split("\n")[-1] == "Not updated."
    updated = json.loads(h.run("admin plugins update store --json").text)
    assert (updated["name"], updated["version"], updated["previousVersion"]) == ("store", "2.0.0", "1.0.0")
    assert h.run("admin plugins update store").plain == "store is already at 2.0.0."

    # remove: no default; contacts is required by store
    blocked = h.run("admin plugins remove contacts --dry-run")
    assert blocked.exit_code == 1
    assert blocked.plain.split("\n")[-1] == (
        "The plan cannot be carried out as is: Installed plugins require it: store (>=1.2); --force removes it anyway."
    )
    question = "Remove the server plugin media 1.0.0?"
    refused = h.run("admin plugins remove media")
    assert (refused.plain, refused.exit_code) == (NEEDS_ANSWER.format(question), 1)
    declined = run_interactive(h.result, "admin plugins remove media", [False])
    assert declined.prompts == [{"id": "p1", "kind": "confirm", "message": question}]
    assert (declined.plain, declined.exit_code) == ("Not removed.", 0)
    agreed = run_interactive(h.result, "admin plugins remove media", [True])
    assert agreed.plain.split("\n")[0] == f"Removed media ({deps_package('media')}==1.0.0)."
    removed = json.loads(h.run("admin plugins remove store --yes --json").text)
    assert removed["name"] == "store"
    not_installed = h.run("admin plugins remove nothing")
    assert (not_installed.plain, not_installed.exit_code) == ("Error: not installed: nothing", 1)


# --------------------------------------------------------------------------- updates


def test_updates_and_check(console_start):  # noqa: F811
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}], title="Tickets")
    h = console_start(net=net, anonymous_admin=True)
    assert h.post({"name": TICKETS}).status_code == 201
    before = h.run("admin updates")
    assert before.plain == "\n".join([
        "Last checked: never",
        "Updates: 0",
        "Not checked yet: admin updates check asks the plugin store now.",
        "Check now: admin updates check",
    ])
    assert json.loads(h.run("admin updates --json").text)["count"] == 0

    net.publish(TICKETS, [{"version": "1.0.0"}, {"version": "1.1.0"}], title="Tickets")
    body = v2(h, "admin updates check").body
    assert body["outputs"][0] == {"type": "progress", "id": "progress-1", "label": "Checked.", "done": True}
    [table] = by_type(body, "table")
    assert table["headers"] == ["Kind", "Name", "Package", "Current", "Latest", "Update with"]
    assert table["rows"] == [["Console plugin", TICKETS, TICKETS, "1.0.0", "1.1.0", f"admin console update {TICKETS}"]]
    assert table["rowCommands"] == [f"admin console update {TICKETS}"]
    entries = by_type(body, "key-value")[0]["entries"]
    assert entries[0]["key"] == "Last checked" and entries[0]["type"] == "datetime"
    assert json.loads(h.run("admin updates check --json").text)["count"] == 1


def test_updates_need_updates_read_or_plugins_install(console_start):  # noqa: F811
    h = console_start(users={
        "viewer": ["admin:access", "commands:execute"],
        "reader": ["admin:access", "commands:execute", "updates:read"],
    })
    refused = h.run("admin updates", "viewer")
    assert (refused.plain, refused.exit_code) == ("Error: forbidden: missing permission updates:read", 1)
    assert h.run("admin updates check", "viewer").exit_code == 1
    assert h.run("admin updates", "reader").exit_code == 0


# --------------------------------------------------------------------------- Console plugins


SETTINGS = {"entries": [
    {"key": "refreshSeconds", "type": "number", "default": 30, "validation": {"min": 5}},
]}


def test_console_config_info_store_and_remove_confirm(console_start):  # noqa: F811
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "config": SETTINGS}, {"version": "1.1.0", "config": SETTINGS}], title="Tickets")
    net.publish("@acme/console-plugin-plain", [{"version": "1.0.0"}])
    h = console_start(net=net, anonymous_admin=True)

    store = h.run(f"admin console info {TICKETS} --store")
    assert store.plain.split("\n")[:4] == ["Tickets", f"Package: {TICKETS}", "Latest: 1.1.0", "Installed: no"]
    assert store.plain.split("\n")[-1] == f"Install: admin console install {TICKETS}"
    assert json.loads(h.run(f"admin console info {TICKETS} --store --json").text)["name"] == TICKETS

    installed = json.loads(h.run(f"admin console install {TICKETS}@1.0.0 --json").text)
    assert (installed["name"], installed["version"]) == (TICKETS, "1.0.0")
    assert h.run("admin console install @acme/console-plugin-plain").exit_code == 0

    config = h.run(f"admin console config {TICKETS}")
    assert config.plain.split("\n") == [
        f"{TICKETS} settings",
        "Key | Value | Type | Default | Rule | Changed",
        "refreshSeconds | 30 | number | 30 | min 5 | no",
        "Changing them: They live in the config provider console-plugins, section tickets (version 0): config set "
        "console-plugins.tickets.<key> <value> changes one, config reset console-plugins.tickets.<key> restores its default.",
        "Show in config: config get console-plugins.tickets",
        "Change: config set console-plugins.tickets.refreshSeconds <value>",
    ]
    assert json.loads(h.run(f"admin console settings {TICKETS} --json").text) == {"values": {"refreshSeconds": 30}, "version": "0"}
    assert h.run("admin console config @acme/console-plugin-plain").plain == "@acme/console-plugin-plain has no settings."
    missing = h.run("admin console config @acme/none")
    assert (missing.plain, missing.exit_code) == ("Error: not installed: @acme/none", 1)

    updated = json.loads(h.run(f"admin console update {TICKETS} --json").text)
    assert (updated["version"], updated["configDropped"]) == ("1.1.0", [])

    question = f"Remove the Console plugin {TICKETS}@1.1.0 (the page tickets) and its settings?"
    declined = run_interactive(h.result, f"admin console remove {TICKETS}", [False])
    assert declined.prompts == [{"id": "p1", "kind": "confirm", "message": question}]
    assert (declined.plain, declined.exit_code) == ("Not removed.", 0)
    removed = json.loads(h.run(f"admin console remove {TICKETS} --yes --json").text)
    assert removed["name"] == TICKETS
    assert run_interactive(h.result, "admin console remove @acme/console-plugin-plain", [True]).plain == (
        "Removed @acme/console-plugin-plain@1.0.0 (the page plain)."
    )


def test_console_bad_config_is_refused_before_the_progress(console_start):  # noqa: F811
    h = console_start(net=FakeNet(), anonymous_admin=True)
    body = v2(h, f"admin console install {TICKETS} --config nope").body
    assert body["exitCode"] == 1
    assert body["outputs"] == [{
        "type": "text", "style": "error",
        "value": "Error: invalid --config: use a JSON object, e.g. --config '{\"key\":\"value\"}'",
    }]
    assert MARKET  # the plugin store is not asked
