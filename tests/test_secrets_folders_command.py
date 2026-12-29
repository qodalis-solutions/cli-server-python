"""The commands of folders, rules, access and environments: each needs its route's permission, answers ``--json`` as the API does, and goes through the
rules of the vault."""

from __future__ import annotations

import json
from typing import Any

from .command_helpers import run_command, sub_permissions
from .secrets_helpers import rig

USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "ruler": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
    "nobody": ["commands:execute"],
}


def _json(result: Any) -> Any:
    return json.loads(result.text)


def test_each_declares_the_permission_of_its_route(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        perms = sub_permissions(cli, "secrets")
        for name, expected in {
            "folders": ["secrets:read"], "folder": ["secrets:read"], "folder-set": ["secrets:write"], "folder-rm": ["secrets:write"], "folder-rename": ["secrets:admin"],
            "rules": ["secrets:read"], "rules-set": ["secrets:write"], "access": ["secrets:read"], "envs": ["secrets:read"],
        }.items():
            assert perms[name] == expected


def test_folder_makes_and_shows_a_folder_folders_lists_them_folder_rm_deletes_an_empty_one_folder_rename_moves_one_admin(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert run_command(c, cli, "secrets folder-set ops/tools --description Tools --json", t["writer"]).status == 200
        shown = _json(run_command(c, cli, "secrets folder ops/tools --json", t["reader"]))
        assert shown["path"] == "ops/tools" and shown["description"] == "Tools" and shown["rules"] == [] and shown["inherit"] is True
        assert shown["count"] == 0 and shown["explicit"] is True
        run_command(c, cli, "secrets set ops/tools/key --value tool-key-value-1", t["writer"])
        folders = _json(run_command(c, cli, "secrets folders --json", t["reader"]))
        assert [[f["path"], f["count"]] for f in folders if not f["path"].startswith("$")] == [["ops", 1], ["ops/tools", 1]]
        assert "still holds" in run_command(c, cli, "secrets folder-rm ops/tools", t["writer"]).plain
        assert run_command(c, cli, "secrets folder-rename ops/tools --to utils", t["writer"]).status == 403
        renamed = run_command(c, cli, "secrets folder-rename ops/tools --to utils --json", t["admin"])
        body = _json(renamed)
        assert body["renamed"] == 1 and body["from"] == "ops/tools" and body["to"] == "utils"
        assert cli.builder.secrets.get_sync("utils/key") == "tool-key-value-1"
        run_command(c, cli, "secrets rm utils/key", t["writer"])
        assert "Deleted" in run_command(c, cli, "secrets folder-rm utils", t["writer"]).plain
        events = [e.event for e in audit.entries]
        for event in ("secrets.folder.put", "secrets.folder.rename", "secrets.folder.delete"):
            assert event in events
        assert "tool-key-value-1" not in str([vars(e) for e in audit.entries])


def test_folder_details_audit_and_text_output(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        done = run_command(c, cli, "secrets folder-set ops --description Ops", t["writer"])
        assert "Saved the folder ops." in done.text
        assert any(e.event == "secrets.folder.put" and e.details == "ops" and e.actor == "writer" for e in audit.entries)
        ruled = run_command(c, cli, 'secrets folder-set ops --rule "user:ann=read,write"', t["admin"])
        assert "Saved the folder ops." in ruled.text
        assert any(e.event == "secrets.folder.put" and e.details == "ops (rules)" for e in audit.entries)
        assert "ops: Ops (0 secret(s))" in run_command(c, cli, "secrets folder ops", t["admin"]).text
        # the rule names ann: the reader does not see the folder at all
        assert "no folder ops" in run_command(c, cli, "secrets folder ops", t["reader"]).text
        assert "to change a folder use folder-set" in run_command(c, cli, "secrets folder ops --description x", t["writer"]).text
        assert "no folder nope" in run_command(c, cli, "secrets folder nope", t["reader"]).text
        assert "usage: secrets folder" in run_command(c, cli, "secrets folder", t["reader"]).text
        renamed = run_command(c, cli, "secrets folder-rename ops --to ops2", t["admin"])
        assert "Renamed ops to ops2: 0 secret(s) moved, 0 reference(s) rewritten." in renamed.text
        assert any(e.event == "secrets.folder.rename" and e.details == "ops -> ops2 (0 renamed)" for e in audit.entries)
        assert "usage: secrets folder-rename" in run_command(c, cli, "secrets folder-rename ops2", t["admin"]).text
        assert "Deleted the folder ops2." in run_command(c, cli, "secrets folder-rm ops2", t["admin"]).text
        assert any(e.event == "secrets.folder.delete" and e.details == "ops2" for e in audit.entries)
        assert "no folder ops2" in run_command(c, cli, "secrets folder-rm ops2", t["admin"]).text
        listed = run_command(c, cli, "secrets folders", t["reader"])
        assert "$settings" in listed.plain and "$connections" in listed.plain


def test_refuses_callers_without_the_permission(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert run_command(c, cli, "secrets folders", t["nobody"]).status == 403
        assert run_command(c, cli, "secrets folder-set a", t["reader"]).status == 403
        assert run_command(c, cli, "secrets folder-rm a", t["reader"]).status == 403
        assert run_command(c, cli, "secrets rules-set a --clear", t["reader"]).status == 403
        assert run_command(c, cli, "secrets rules a", t["nobody"]).status == 403
        assert run_command(c, cli, "secrets access a", t["nobody"]).status == 403
        assert run_command(c, cli, "secrets envs", t["nobody"]).status == 403


def test_rules_sets_the_rules_of_a_secret_admin_right_needed_shows_them_access_answers_who_may_do_what(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        run_command(c, cli, "secrets set prod/db --value prod-db-value-1", t["writer"])
        # writer holds secrets:write only: no rule edit without secrets:admin or the admin action
        assert "admin" in run_command(c, cli, "secrets rules-set prod/db --rule user:ann=read,write", t["writer"]).plain
        assert run_command(c, cli, 'secrets rules-set prod/db --rule "user:ann=read,write;group:dev=read" --json', t["admin"]).status == 200
        shown = _json(run_command(c, cli, "secrets rules prod/db --json", t["admin"]))
        assert shown["rules"] == [
            {"subject": {"kind": "user", "id": "ann"}, "actions": ["read", "write"], "origin": {"kind": "secret", "path": "prod/db"}},
            {"subject": {"kind": "group", "id": "dev"}, "actions": ["read"], "origin": {"kind": "secret", "path": "prod/db"}},
        ]
        allowed = _json(run_command(c, cli, "secrets access prod/db --check user:ann --action write --json", t["admin"]))
        assert allowed["allowed"] is True and allowed["reason"] == "rule" and allowed["name"] == "prod/db" and allowed["action"] == "write"
        assert _json(run_command(c, cli, "secrets access prod/db --check user:bob --action read --json", t["admin"]))["allowed"] is False
        assert "kind:id" in run_command(c, cli, "secrets access prod/db --check nonsense", t["admin"]).plain
        assert run_command(c, cli, "secrets rules-set prod/db --clear --no-inherit --json", t["admin"]).status == 200
        after = _json(run_command(c, cli, "secrets rules prod/db --json", t["admin"]))
        assert after["inherit"] is False and after["rules"] == []
        assert "kind" in run_command(c, cli, "secrets rules-set prod/db --rule robot:x=read", t["admin"]).plain
        details = [e.details for e in audit.entries if e.event == "secrets.rules"]
        assert details == ["prod/db: 2 rule(s)", "prod/db: 0 rule(s), not inherited"]


def test_a_secret_the_caller_may_not_read_is_not_found_by_any_command(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        run_command(c, cli, "secrets set prod/db --value prod-db-value-1", t["admin"])
        run_command(c, cli, "secrets folder-set prod --rule user:admin=admin", t["admin"])
        run_command(c, cli, "secrets folder-set prod --rule user:admin=admin --json", t["admin"])
        assert "no secret" in run_command(c, cli, "secrets rules prod/db --json", t["reader"]).plain
        versions = run_command(c, cli, "secrets versions prod/db", t["reader"]).plain
        assert "no secret" in versions or "not found" in versions.lower()
        assert _json(run_command(c, cli, "secrets list --json", t["reader"]))["total"] == 0
        assert _json(run_command(c, cli, "secrets list --json", t["admin"]))["total"] == 1


def test_envs_shows_the_environment_of_the_server_and_the_known_ones_env_works_on_set_reveal_versions_rm_and_list(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert _json(run_command(c, cli, "secrets envs --json", t["reader"])) == {"environment": None, "environments": ["dev", "staging", "prod"]}
        plain = run_command(c, cli, "secrets envs", t["reader"]).text
        assert "This server has no environment: it reads the base values." in plain and "Environments: dev, staging, prod" in plain
        run_command(c, cli, "secrets set db --value base-value-1111", t["writer"])
        assert run_command(c, cli, "secrets set db --env prod --value prod-value-1111", t["writer"]).status == 200
        assert "unknown environment" in run_command(c, cli, "secrets set db --env nope --value x-value-123456", t["writer"]).plain
        assert "environment name" in run_command(c, cli, "secrets set db --env Bad --value x-value-123456", t["writer"]).plain
        assert "prod-value-1111" in run_command(c, cli, "secrets reveal db --env prod --reason testing --json", t["admin"]).text
        assert "base-value-1111" in run_command(c, cli, "secrets reveal db --reason testing --json", t["admin"]).text
        listed = _json(run_command(c, cli, "secrets list --env prod --json", t["reader"]))
        assert [[i["name"], i.get("environment")] for i in listed["items"]] == [["db", "prod"]]
        assert _json(run_command(c, cli, "secrets versions db --env prod --json", t["reader"]))["total"] == 1
        assert "Deleted" in run_command(c, cli, "secrets rm db --env prod", t["writer"]).plain
        assert cli.builder.secrets.describe_sync("db").environments == []
        assert "prod-value-1111" not in str([vars(e) for e in audit.entries])
