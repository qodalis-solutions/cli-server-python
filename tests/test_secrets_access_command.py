"""The ``secrets`` command under access rules: every operation goes through the caller's view, so a hidden secret answers "not found", a visible one
without the right is refused, and rules are changed only with ``secrets:admin`` or the admin right."""

from __future__ import annotations

import json
from typing import Any

from .command_helpers import run_command
from .secrets_helpers import rig

USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "other": ["secrets:read", "commands:execute"],
    "outsider": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "ruler": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "peeker": ["secrets:read", "secrets:reveal", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}
VALUE = "prod-db-value-1"


def _json(result: Any) -> Any:
    return json.loads(result.text)


def _prepare(cli: Any, c: Any, t: dict[str, str]) -> None:
    """``prod/db`` and ``prod/api`` under a folder with rules: group readers read, writer writes, ruler administers, revealer reveals; ``public/info`` has none."""
    run_command(c, cli, f"secrets set prod/db --value {VALUE}", t["admin"])
    run_command(c, cli, "secrets set prod/api --value prod-api-value-1", t["admin"])
    run_command(c, cli, "secrets set public/info --value public-info-val1", t["admin"])
    rules = "user:reader=read;user:writer=write;user:ruler=admin;user:revealer=reveal;user:peeker=read"
    done = run_command(c, cli, f'secrets folder-set prod --description Production --rule "{rules}"', t["admin"])
    assert done.exit_code == 0, done.text


def test_a_hidden_secret_answers_not_found_on_every_sub_command(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        _prepare(cli, c, t)
        for line in (
            "secrets rm prod/db", "secrets reveal prod/db --reason testing", "secrets versions prod/db",
            "secrets activity prod/db", "secrets access prod/db", "secrets rules prod/db", "secrets rotate prod/db --generate token", "secrets restore prod/db --version 1",
        ):
            res = run_command(c, cli, line, t["outsider"])
            assert res.status == 200 and res.exit_code == 1, line
            assert "no secret" in res.text or "not found" in res.text.lower(), (line, res.text)
        # writing a name only the folders above can judge answers as a name that is not there does (re-review finding 2)
        hidden = run_command(c, cli, "secrets set prod/db --value x-value-123456", t["outsider"])
        missing = run_command(c, cli, "secrets set prod/not-there --value x-value-123456", t["outsider"])
        assert (hidden.exit_code, hidden.text.replace("prod/db", "N")) == (missing.exit_code, missing.text.replace("prod/not-there", "N"))
        assert VALUE not in run_command(c, cli, "secrets list", t["other"]).text
        assert _json(run_command(c, cli, "secrets list --json", t["other"]))["total"] == 1
        folders = _json(run_command(c, cli, "secrets folders --json", t["other"]))
        assert [f["path"] for f in folders if not f["path"].startswith("$")] == ["public"]
        assert cli.builder.secrets.get_sync("prod/db") == VALUE


def test_a_visible_secret_without_the_right_is_refused(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        _prepare(cli, c, t)
        # reader reads (the list shows it); revealer holds the global permissions and the reveal rule only
        assert _json(run_command(c, cli, "secrets list --json", t["reader"]))["total"] == 3  # prod/db, prod/api, public/info
        res = run_command(c, cli, "secrets rm prod/db", t["writer"])
        assert res.exit_code == 1 and "you may not" in res.text
        assert cli.builder.secrets.get_sync("prod/db") == VALUE
        assert "Replaced prod/db" in run_command(c, cli, "secrets set prod/db --value written-by-writer-1", t["writer"]).text
        assert "written-by-writer-1" in run_command(c, cli, "secrets reveal prod/db --reason testing", t["revealer"]).text
        refused = run_command(c, cli, "secrets set prod/db --value x-value-123456", t["revealer"])
        assert refused.exit_code == 1 and "you may not change prod/db" in refused.text
        assert "you may not reveal prod/db" in run_command(c, cli, "secrets reveal prod/db --reason testing", t["peeker"]).text
        assert "Deleted prod/db" in run_command(c, cli, "secrets rm prod/db", t["ruler"]).text


def test_rules_are_changed_with_secrets_admin_or_the_admin_right_and_audited_without_a_value(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        _prepare(cli, c, t)
        rule = "user:other=read"
        assert "needs secrets:admin or the admin right" in run_command(c, cli, f"secrets rules-set prod/api --rule {rule}", t["writer"]).text
        assert "needs secrets:admin or the admin right" in run_command(c, cli, "secrets folder-set prod --rule user:other=read", t["writer"]).text
        assert "Saved the folder prod." not in run_command(c, cli, "secrets folder-set prod --rule user:other=read", t["writer"]).text
        assert run_command(c, cli, f"secrets rules-set prod/api --rule {rule}", t["ruler"]).exit_code == 0
        access = _json(run_command(c, cli, "secrets access prod/api --json", t["reader"]))
        assert access["inherit"] is True
        assert {"subject": {"kind": "user", "id": "other"}, "actions": ["read"], "origin": {"kind": "secret", "path": "prod/api"}} in access["rules"]
        assert any(r["origin"] == {"kind": "folder", "path": "prod"} for r in access["rules"])
        table = run_command(c, cli, "secrets rules prod/api", t["reader"]).plain
        assert "user:other" in table and "secret prod/api" in table and "folder prod" in table
        assert "give --rule kind:id=actions, --clear or --no-inherit" in run_command(c, cli, "secrets rules-set prod/api", t["ruler"]).text
        assert "to change the rules use rules-set" in run_command(c, cli, "secrets rules prod/api --clear", t["ruler"]).text
        assert any(e.event == "secrets.rules" and e.details == "prod/api: 1 rule(s)" and e.actor == "ruler" for e in audit.entries)
        assert VALUE not in str([vars(e) for e in audit.entries])


def test_missing_secrets_take_no_rules_and_managed_ones_refuse_them(tmp_path):
    from qodalis_cli_server_abstractions import CliSecretSetOptions

    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert "no secret nope" in run_command(c, cli, "secrets rules-set nope --clear", t["admin"]).text
        assert "no secret nope" in run_command(c, cli, "secrets rules nope", t["admin"]).text
        c.portal.call(lambda: cli.builder.secrets.set("config:p:s:k", VALUE, CliSecretSetOptions(managed=True)))
        assert "is managed by the server and takes no rules" in run_command(c, cli, "secrets rules-set config:p:s:k --clear", t["admin"]).text


def test_access_check_prints_a_sentence_and_validates_the_action(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        _prepare(cli, c, t)
        yes = run_command(c, cli, "secrets access prod/db --check user:reader --action read", t["admin"])
        assert "user:reader may read prod/db (rule)" in yes.text
        no = run_command(c, cli, "secrets access prod/db --check user:nobody", t["admin"])
        assert "user:nobody may not read prod/db (denied)" in no.text
        assert "action is one of use, read, reveal, write, admin" in run_command(c, cli, "secrets access prod/db --check user:x --action fly", t["admin"]).text
        plugin = _json(run_command(c, cli, "secrets access public/info --check plugin:weather --action use --json", t["admin"]))
        assert plugin["allowed"] is True and plugin["reason"] == "baseline"


def test_bad_rule_syntax_and_bad_env_are_one_line_errors(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert "a rule is kind:id=action[,action]" in run_command(c, cli, "secrets rules-set a --rule nonsense", t["admin"]).text
        assert "env is an environment name" in run_command(c, cli, "secrets list --env Bad", t["reader"]).text
        assert "env is an environment name" in run_command(c, cli, "secrets reveal a --env Bad --reason testing", t["admin"]).text
