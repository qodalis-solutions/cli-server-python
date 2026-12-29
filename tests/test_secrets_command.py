"""The ``secrets`` command: each sub-command needs its route's permission and prints no value except ``reveal``."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliSecretSetOptions

from .command_helpers import run_command, sub_permissions
from .interactive_helpers import CANCEL, run_interactive
from .secrets_helpers import rig

VALUE = "hunter2-hunter2"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:reveal", "commands:execute"],
    "nobody": ["commands:execute"],
}


def test_each_sub_command_declares_the_permission_of_its_route(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert sub_permissions(cli, "secrets") == {
            "list": ["secrets:read"], "status": ["secrets:read"], "set": ["secrets:write"], "rm": ["secrets:write"],
            "reveal": ["secrets:reveal"], "versions": ["secrets:read"], "restore": ["secrets:write"], "rotate": ["secrets:write"], "generate": ["secrets:write"], "activity": ["secrets:read"],
            "folders": ["secrets:read"], "folder": ["secrets:read"], "folder-set": ["secrets:write"], "folder-rm": ["secrets:write"], "folder-rename": ["secrets:admin"],
            "rules": ["secrets:read"], "rules-set": ["secrets:write"], "access": ["secrets:read"], "envs": ["secrets:read"],
            "mounts": ["secrets:read"], "mount-backends": ["secrets:read"], "mount-add": ["secrets:admin"], "mount-test": ["secrets:admin"], "mount-refresh": ["secrets:admin"],
            "mount-rm": ["secrets:admin"], "import": ["secrets:write"], "export": ["secrets:admin"], "restore-file": ["secrets:admin"],
            "migrate": ["secrets:admin"], "rekey": ["secrets:admin"],
        }


def test_refuses_callers_without_the_permission(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert run_command(c, cli, "secrets list", t["nobody"]).status == 403
        assert run_command(c, cli, "secrets set a --value x", t["reader"]).status == 403
        assert run_command(c, cli, "secrets reveal a --reason because", t["writer"]).status == 403
        assert run_command(c, cli, "secrets rekey", t["revealer"]).status == 403
        assert run_command(c, cli, "secrets migrate", t["writer"]).status == 403
        assert cli.builder.secrets.get_sync("a") is None


def test_set_value_stores_it_and_prints_no_value_list_and_status_print_none_either(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        done = run_command(c, cli, f'secrets set db:password --value {VALUE} --description "the db"', t["writer"])
        assert "Created db:password" in done.text
        assert VALUE not in done.text
        assert cli.builder.secrets.get_sync("db:password") == VALUE
        listed = run_command(c, cli, "secrets list", t["reader"])
        assert "db:password" in listed.text
        assert VALUE not in listed.text
        status = run_command(c, cli, "secrets status", t["reader"])
        assert "generated" in status.text
        assert VALUE not in status.text
        assert "Key source" in run_command(c, cli, "secrets", t["reader"]).text
        denied = run_command(c, cli, "secrets", t["nobody"])
        assert "forbidden: missing permission secrets:read" in denied.text
        assert denied.exit_code == 1
        assert any(e.event == "secrets.create" and e.details == "db:password" and e.actor == "writer" for e in audit.entries)
        assert VALUE not in str([vars(e) for e in audit.entries])


def test_set_without_value_asks_for_it_with_a_password_prompt_when_the_terminal_can_otherwise_it_says_so(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        no_tty = run_command(c, cli, "secrets set k", t["writer"])
        assert "--value" in no_tty.text
        assert cli.builder.secrets.get_sync("k") is None
        asked = run_interactive(cli, 'secrets set k --description "from a prompt"', [VALUE])
        assert [p["kind"] for p in asked.prompts] == ["password"]
        assert asked.exit_code == 0
        assert VALUE not in asked.plain
        assert cli.builder.secrets.get_sync("k") == VALUE
        cancelled = run_interactive(cli, "secrets set j", [CANCEL])
        assert cancelled.exit_code == 1
        assert cli.builder.secrets.get_sync("j") is None


def test_reveal_needs_reason_and_prints_the_value_rm_deletes(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        c.portal.call(lambda: cli.builder.secrets.set("tok", VALUE))
        no_reason = run_command(c, cli, "secrets reveal tok", t["revealer"])
        assert "--reason" in no_reason.text
        assert VALUE not in no_reason.text
        ok = run_command(c, cli, 'secrets reveal tok --reason "support case"', t["revealer"])
        assert VALUE in ok.text
        entry = next(e for e in audit.entries if e.event == "secrets.reveal")
        assert (entry.details, entry.actor) == ("tok: support case", "revealer")
        rm = run_command(c, cli, "secrets rm tok", t["writer"])
        assert "Deleted tok" in rm.text
        assert cli.builder.secrets.get_sync("tok") is None
        assert "no secret tok" in run_command(c, cli, "secrets rm tok", t["writer"]).text


def test_managed_secrets_cannot_be_set_or_removed_rekey_and_migrate_run_for_root(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        c.portal.call(lambda: cli.builder.secrets.set("config:p:s:k", VALUE, CliSecretSetOptions(managed=True)))
        assert "managed" in run_command(c, cli, "secrets rm config:p:s:k", t["writer"]).text
        assert "managed" in run_command(c, cli, "secrets set config:p:s:k --value x", t["writer"]).text
        assert cli.builder.secrets.get_sync("config:p:s:k") == VALUE
        assert "0 secret(s) re-wrapped" in run_command(c, cli, "secrets rekey", t["root"]).text
        assert "0 setting(s) moved" in run_command(c, cli, "secrets migrate", t["root"]).text
        assert cli.registry.find_processor("secrets") is not None
