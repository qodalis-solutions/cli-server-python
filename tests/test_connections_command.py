"""The ``connections`` command: each sub-command needs its route's permission, secret fields are never printed, --set/--ask, audit.

Ported from cli-server-node ``src/__tests__/connections-command.test.ts``."""

from __future__ import annotations

import time

from qodalis_cli_server_abstractions.connections import CliConnectionTesterResult, CliConnectionUse

from .command_helpers import run_command, sub_permissions
from .interactive_helpers import run_interactive
from .secrets_helpers import rig

PASSWORD = "hunter2-hunter2"
USERS = {
    "reader": ["connections:read", "commands:execute"],
    "writer": ["connections:read", "connections:write", "commands:execute"],
    "nobody": ["commands:execute"],
}


def test_each_sub_command_declares_the_permission_of_its_api_route(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert sub_permissions(cli, "connections") == {
            "list": ["connections:read"], "show": ["connections:read"], "add": ["connections:write"], "set": ["connections:write"],
            "rm": ["connections:write"], "test": ["connections:write"], "default": ["connections:write"], "types": ["connections:read"],
        }


def test_refuses_callers_without_the_permission(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert run_command(c, cli, "connections list", t["nobody"]).status == 403
        assert run_command(c, cli, "connections types", t["nobody"]).status == 403
        assert run_command(c, cli, "connections add a --type sqlite --set file=a.db", t["reader"]).status == 403
        assert run_command(c, cli, "connections rm a", t["reader"]).status == 403
        assert cli.builder.connections.get("a") is None
        denied = run_command(c, cli, "connections", t["nobody"])
        assert "forbidden: missing permission connections:read" in denied.text
        assert denied.exit_code == 1


def test_add_set_creates_types_the_values_makes_the_first_of_a_kind_the_default_list_show_and_types_print_no_secret(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        add = run_command(c, cli, f'connections add main --type postgres --description "orders db" --set host=db.example.com database=app username=app password={PASSWORD} port=6432', t["writer"])
        assert "Created main (the default sql connection)" in add.text
        assert PASSWORD not in add.text
        record = cli.builder.connections.get("main")
        assert record.description == "orders db" and record.settings["host"] == "db.example.com" and record.settings["port"] == 6432
        assert record.secrets["password"] == {"isSet": True}
        assert cli.builder.secrets.get_sync("connection:main:password") == PASSWORD
        listed = run_command(c, cli, "connections list --kind sql", t["reader"])
        assert "main" in listed.text and PASSWORD not in listed.text
        show = run_command(c, cli, "connections show main", t["reader"])
        assert "db.example.com" in show.text and "(set)" in show.text and PASSWORD not in show.text
        types = run_command(c, cli, "connections types", t["reader"])
        assert "postgres" in types.text and "password*" in types.text
        assert "main" in run_command(c, cli, "connections", t["reader"]).text
        time.sleep(0.02)
        assert any(e.event == "connections.create" and e.details == "main" and e.actor == "writer" for e in audit.entries)
        assert PASSWORD not in str([vars(e) for e in audit.entries])


def test_add_reports_a_field_error_on_one_line_a_missing_type_or_set_pair_is_explained(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        bad = run_command(c, cli, "connections add main --type postgres --set host=h", t["writer"])
        assert bad.exit_code == 1 and "database" in bad.text
        assert "--type" in run_command(c, cli, "connections add main", t["writer"]).text
        assert "key=value" in run_command(c, cli, "connections add main --type sqlite --set nonsense", t["writer"]).text
        assert "unknown field" in run_command(c, cli, "connections add main --type sqlite --set what=x file=a.db", t["writer"]).text
        assert cli.builder.connections.get("main") is None


def test_set_changes_fields_and_clears_with_key_equals_secret_name_points_a_secret_field_at_a_shared_secret(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        c.portal.call(lambda: cli.builder.secrets.set("shared:pw", "shared-password-1"))
        run_command(c, cli, f"connections add main --type postgres --set host=h database=d password={PASSWORD}", t["writer"])
        changed = run_command(c, cli, "connections set main --set host=other.example.com password=secret://shared:pw", t["writer"])
        assert "Updated main" in changed.text
        record = cli.builder.connections.get("main")
        assert record.settings["host"] == "other.example.com" and record.version == 2
        assert record.secrets["password"] == {"isSet": True, "secretRef": "shared:pw"}
        run_command(c, cli, "connections set main --set password=", t["writer"])
        assert cli.builder.connections.get("main").secrets["password"] == {"isSet": False}
        assert "no connection ghost" in run_command(c, cli, "connections set ghost --set host=h", t["writer"]).text
        assert "nothing to change" in run_command(c, cli, "connections set main", t["writer"]).text


def test_ask_asks_for_a_secret_field_without_echo_when_the_terminal_can_else_says_so(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        no_tty = run_command(c, cli, "connections add main --type postgres --set host=h database=d --ask password", t["writer"])
        assert "--set password=" in no_tty.text
        assert cli.builder.connections.get("main") is None
        asked = run_interactive(cli, "connections add main --type postgres --set host=h database=d --ask password", [PASSWORD])
        assert [p["kind"] for p in asked.prompts] == ["password"]
        assert asked.exit_code == 0 and PASSWORD not in asked.plain
        assert cli.builder.secrets.get_sync("connection:main:password") == PASSWORD


def test_default_test_and_rm_rm_refuses_a_used_connection_unless_force(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        run_command(c, cli, "connections add a --type sqlite --set file=a.db", t["writer"])
        run_command(c, cli, "connections add b --type sqlite --set file=b.db", t["writer"])
        assert "b is the default sql connection" in run_command(c, cli, "connections default b", t["writer"]).text
        assert cli.builder.connections.default_of("sql").name == "b"

        async def ok(connection):
            return CliConnectionTesterResult(ok=True, server_version="3.45")

        cli.builder.add_connection_tester("sqlite", ok)
        tested = run_command(c, cli, "connections test a", t["writer"])
        assert "a works" in tested.text and "3.45" in tested.text
        cli.builder.connections.add_usage_provider(lambda n: [CliConnectionUse(kind="source", source="orders")] if n == "a" else [])
        assert "--force" in run_command(c, cli, "connections rm a", t["writer"]).text
        assert cli.builder.connections.get("a") is not None
        assert "Deleted a" in run_command(c, cli, "connections rm a --force", t["writer"]).text
        assert "no connection a" in run_command(c, cli, "connections rm a", t["writer"]).text
        time.sleep(0.02)
        assert {"connections.create", "connections.default", "connections.test", "connections.delete"} <= {e.event for e in audit.entries}


def test_test_of_a_failing_connection_exits_1_with_the_scrubbed_message(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        run_command(c, cli, f"connections add main --type postgres --set host=h database=d password={PASSWORD}", t["writer"])

        async def failing(conn):
            return CliConnectionTesterResult(ok=False, message=f"refused for {conn.connection_string}")

        cli.builder.add_connection_tester("postgres", failing)
        failed = run_command(c, cli, "connections test main", t["writer"])
        assert failed.exit_code == 1 and "refused" in failed.text and PASSWORD not in failed.text
