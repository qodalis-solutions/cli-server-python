"""The definitions API, terminal commands and MCP tools: every route and command once for success and once for its permission; answers asserted field by field."""

from __future__ import annotations

import json
import re
from typing import Any

from qodalis_server.mcp import McpCallContext
from qodalis_server_jobs.definitions.mcp import JobDefinitionsMcpToolProvider
from qodalis_server_jobs.events import JOBS_EVENTS, JOB_DEFINITION_EVENTS

from .command_helpers import run_command
from .jobs_helpers import D, SYSTEM_JOBS_CALLER, V1, jobs_rig

USERS = {"reader": ["jobs:read", "commands:execute"], "editor": ["jobs:read", "jobs:manage", "jobs:edit", "commands:execute", "http:request"], "manager": ["jobs:read", "jobs:manage", "commands:execute"],
         "author": ["jobs:read", "jobs:edit", "commands:execute"], "none": ["commands:execute"]}


def definition(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "title": f"{name} title", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo hi"]}, **extra}


def ONE(name: str, interval: str = "1m") -> str:  # noqa: N802
    return "'" + json.dumps({"name": name, "interval": interval, "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo hi"]}}) + "'"


def YAML(name: str) -> str:  # noqa: N802
    return f"name: {name}\ninterval: 1m\npermissions: [commands:execute]\nrun:\n  type: command\n  commands: [echo hi]\n"


def test_job_created_updated_and_deleted_are_published_by_the_api_with_the_ids_the_catalog_describes() -> None:
    with jobs_rig(USERS) as r:
        seen: list[dict[str, Any]] = []
        r.cli.event_bus.subscribe("job:*", lambda e: seen.append({"type": e.type, "data": e.data}))
        assert r.api("post", "", "editor", {"definition": definition("evented")}).status_code == 201
        assert r.api("put", "/evented", "editor", {"definition": definition("evented", title="new title"), "expectedRevision": 1}).status_code == 200
        assert r.api("delete", "/evented", "editor").status_code == 204
        relevant = [e for e in seen if e["type"] in ("job:created", "job:updated", "job:deleted")]
        assert [e["type"] for e in relevant] == ["job:created", "job:updated", "job:deleted"]
        assert all(e["data"]["jobId"] == "def:evented" for e in relevant)
        declared = [x.type for x in [*JOBS_EVENTS, *JOB_DEFINITION_EVENTS]]
        for t in ("job:created", "job:updated", "job:deleted", "job:source-error"):
            assert t in declared


def test_create_list_get_update_test_versions_restore_delete_the_answers_of_section_17_field_by_field() -> None:
    with jobs_rig(USERS) as r:
        api = r.api
        created = api("post", "", "editor", {"definition": definition("nightly", schedule="0 3 * * *", timeZone="Europe/Bucharest", enabled=True)})
        assert created.status_code == 201
        body = created.json()
        assert sorted(body) == ["definition", "definitionVersion", "enabled", "id", "kind", "name", "origin", "revision"]
        assert (body["id"], body["name"], body["origin"], body["kind"], body["revision"], body["enabled"], body["definitionVersion"]) == ("def:nightly", "nightly", "ui", "command", 1, True, 1)
        assert body["definition"] == {"name": "nightly", "title": "nightly title", "enabled": True, "schedule": "0 3 * * *", "timeZone": "Europe/Bucharest", "permissions": ["commands:execute"],
                                      "run": {"type": "command", "commands": ["echo hi"]}}
        for jid in ("nightly", "def:nightly", "def%3Anightly"):
            got = api("get", f"/{jid}", "reader")
            assert got.status_code == 200
            assert got.json()["id"] == "def:nightly" and got.json()["revision"] == 1 and got.json()["origin"] == "ui"
        listing = api("get", "?size=10", "reader").json()
        assert listing["total"] == 1
        assert listing["items"][0] == {"id": "def:nightly", "name": "nightly", "title": "nightly title", "enabled": True, "origin": "ui", "kind": "command", "revision": 1, "definitionVersion": 1}
        assert api("get", "?q=NIGHT", "reader").json()["total"] == 1
        assert api("get", "?q=zzz", "reader").json() == {"items": [], "total": 0}

        updated = api("put", "/nightly", "editor", {"definition": definition("nightly", title="Two"), "expectedRevision": 1})
        assert updated.status_code == 200
        assert (updated.json()["revision"], updated.json()["definitionVersion"], updated.json()["id"]) == (2, 2, "def:nightly") and updated.json()["definition"]["title"] == "Two"
        stale = api("put", "/nightly", "editor", {"definition": definition("nightly"), "expectedRevision": 1})
        assert stale.status_code == 409
        assert stale.json()["error"] == "conflict" and stale.json()["revision"] == 2 and isinstance(stale.json()["message"], str) and set(stale.json()) == {"error", "message", "revision"}

        tested = api("post", "/nightly/test", "editor", {})
        assert tested.status_code == 200
        assert sorted(tested.json()) == ["duration", "logs", "status"]
        assert tested.json()["status"] == "completed" and isinstance(tested.json()["duration"], int)
        logs = tested.json()["logs"]
        assert logs[0]["level"] == "info" and logs[0]["message"] == "$ echo hi" and isinstance(logs[0]["timestamp"], str) and logs[1]["message"] == "hi"
        assert api("post", "", "editor", {"definition": definition("failing", run={"type": "command", "commands": ["boom"]})}).status_code == 201
        failed = api("post", "/failing/test", "editor", {}).json()
        assert failed["status"] == "failed" and failed["error"] == "command failed: boom (exit code 1)"

        versions = api("get", "/nightly/versions", "reader").json()
        assert [v["version"] for v in versions["items"]] == [2, 1] and versions["total"] == 2
        assert all(set(v) == {"version", "savedAt", "savedBy"} for v in versions["items"])
        one = api("get", "/nightly/versions/1", "reader").json()
        assert one["version"] == 1 and one["definition"]["name"] == "nightly" and one["definition"]["title"] == "nightly title"
        assert api("get", "/nightly/versions/9", "reader").status_code == 404
        restored = api("post", "/nightly/versions/1/restore", "editor", {})
        assert restored.status_code == 200 and restored.json()["revision"] == 3 and restored.json()["definitionVersion"] == 3 and restored.json()["definition"]["title"] == "nightly title"

        assert api("delete", "/nightly", "editor").status_code == 204
        assert api("get", "/nightly", "reader").status_code == 404
        assert api("put", "/nightly", "editor", {"definition": definition("nightly"), "expectedRevision": 1}).status_code == 404


def test_every_route_answers_403_without_its_permission() -> None:
    with jobs_rig(USERS) as r:
        api = r.api
        api("post", "", "editor", {"definition": definition("x")})
        reads = [("get", "", None), ("get", "/x", None), ("get", "/x/versions", None), ("get", "/x/versions/1", None), ("get", "/schema", None),
                 ("post", "/yaml/check", {"yaml": YAML("y")}), ("post", "/yaml", {"ids": ["x"]})]
        for method, path, body in reads:
            assert api(method, path, "none", body).status_code == 403, f"{method} {path} as none"
            assert api(method, path, "reader", body).status_code == 200, f"{method} {path} as reader"
        writes = [("post", "", {"definition": definition("z")}), ("put", "/x", {"definition": definition("x"), "expectedRevision": 1}), ("delete", "/x", None), ("post", "/x/test", {}),
                  ("post", "/x/versions/1/restore", {}), ("post", "/import", {"yaml": YAML("imp")})]
        for method, path, body in writes:
            refused = api(method, path, "reader", body)
            assert refused.status_code == 403, f"{method} {path} as reader"
            assert ("jobs:manage" if path.endswith("/test") else "jobs:edit") in refused.json()["error"]
        # jobs:manage alone cannot write a definition; jobs:edit alone can write but not test
        for method, path, body in [w for w in writes if not w[1].endswith("/test")]:
            assert api(method, path, "manager", body).status_code == 403, f"{method} {path} as manager"
        assert api("post", "", "author", {"definition": definition("by-author")}).status_code == 201
        assert api("post", "/by-author/test", "author", {}).status_code == 403
        assert api("post", "/x/test", "manager", {}).status_code != 403
        assert api("get", "/x").status_code == 401


def test_answers_a_missing_field_a_bad_definition_and_a_bad_body_with_the_error_shape() -> None:
    with jobs_rig(USERS) as r:
        api = r.api
        no_definition = api("post", "", "editor", {})
        assert no_definition.status_code == 400 and no_definition.json()["error"] == "invalid_field" and no_definition.json()["field"] == "definition"
        invalid = api("post", "", "editor", {"definition": {"name": "a", "schedule": "x", "run": {"type": "command", "commands": []}}})
        assert invalid.status_code == 400 and invalid.json()["error"] == "invalid_definition"
        assert [[i["code"], i["field"]] for i in invalid.json()["issues"]] == [["invalid_field", "schedule"], ["missing_field", "run.commands"]]
        assert invalid.json()["issues"][0]["severity"] == "error" and "cron" in invalid.json()["issues"][0]["message"]
        assert api("get", "?page=0", "reader").status_code == 400
        assert r.client.post(D, headers={**r.headers("editor"), "content-type": "application/json"}, content="{ nope").status_code >= 400


def test_permission_escalation_an_editor_may_not_grant_what_they_lack() -> None:
    with jobs_rig(USERS) as r:
        refused = r.api("post", "", "editor", {"definition": definition("e", permissions=["commands:execute", "flows:admin"])})
        assert refused.status_code == 403
        assert refused.json()["error"] == "permission_escalation" and refused.json()["permissions"] == ["flows:admin"] and refused.json()["field"] == "permissions"
        assert r.api("post", "", "root", {"definition": definition("e", permissions=["commands:execute", "flows:admin"])}).status_code == 201


def test_get_schema_the_schema_of_one_job_the_kinds_with_their_settings_and_an_etag_that_304s() -> None:
    with jobs_rig(USERS) as r:
        res = r.api("get", "/schema", "reader")
        assert res.status_code == 200
        assert re.match(r'^"[0-9a-f]{20}"$', res.headers["etag"])
        body = res.json()
        assert [[k["type"], k["available"]] for k in body["kinds"]] == [["command", True], ["http", True], ["flow", False]]
        assert body["kinds"][0]["title"] == "Command" and body["kinds"][0]["configSchema"]["required"] == ["commands"]
        assert list(body["kinds"][1]["configSchema"]["properties"]) == ["method", "url", "headers", "body", "expectStatus"]
        assert "2020-12" in body["$schema"] and body["required"] == ["name", "run"]
        assert list(body["properties"]) == ["name", "title", "description", "enabled", "schedule", "time_zone", "interval", "on_event", "filter", "permissions", "params", "run", "retry", "timeout", "overlap",
                                            "notify_on_failure", "group", "tags"]
        assert [x["properties"]["type"]["const"] for x in body["properties"]["run"]["oneOf"]] == ["command", "http"]
        assert body["properties"]["run"]["oneOf"][0]["properties"]["continue_on_error"] == {"type": "boolean", "title": "Continue when a command fails"}
        again = r.client.get(f"{D}/schema", headers={**r.headers("reader"), "If-None-Match": res.headers["etag"]})
        assert again.status_code == 304


def test_with_flows_installed_the_schema_lists_flow_and_every_action_step_type() -> None:
    with jobs_rig(USERS, flows=True) as r:
        kinds = r.api("get", "/schema", "reader").json()["kinds"]
        types = [k["type"] for k in kinds]
        assert {"command", "http", "flow", "jobs.trigger"} <= set(types)
        assert next(k for k in kinds if k["type"] == "flow")["available"] is True
        assert not any(re.match(r"^(trigger|control)\.", t) or t in ("action.command", "action.http") for t in types)
        publish = next(k for k in kinds if k["type"] == "action.publishEvent")
        assert publish["available"] is True and publish["title"] == "Publish an event"
        assert "job" in next(k for k in kinds if k["type"] == "jobs.trigger")["configSchema"]["properties"]


def test_yaml_check_answers_jobs_and_errors_export_answers_yaml_import_answers_definitions() -> None:
    with jobs_rig(USERS) as r:
        api = r.api
        ok = api("post", "/yaml/check", "reader", {"yaml": YAML("a")}).json()
        assert ok == {"jobs": [{"name": "a", "definition": {"name": "a", "interval": "1m", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ["echo hi"]}}, "line": 1, "issues": []}], "errors": []}
        bad = api("post", "/yaml/check", "reader", {"yaml": "name: a\nbogus: 1\n"}).json()
        assert bad["jobs"] == [] and bad["errors"] == [{"line": 2, "column": 1, "code": "unknown_key", "message": "bogus is not a key of a job"}]
        assert api("post", "/yaml/check", "reader", {"yaml": 5}).status_code == 400
        exported = api("post", "/yaml", "reader", {"definition": definition("b", schedule="0 3 * * *")}).json()
        assert exported == {"yaml": "name: b\ntitle: b title\nschedule: 0 3 * * *\npermissions: [commands:execute]\nrun:\n  type: command\n  commands: [echo hi]\n"}
        imported = api("post", "/import", "editor", {"yaml": f"{YAML('i1')}---\n{YAML('i2')}"})
        assert imported.status_code == 201
        assert [[d["name"], d["origin"], d["revision"], d["kind"]] for d in imported.json()["definitions"]] == [["i1", "ui", 1, "command"], ["i2", "ui", 1, "command"]]
        assert "---\nname: i2" in api("post", "/yaml", "reader", {"ids": ["i1", "def:i2"]}).json()["yaml"]
        taken = api("post", "/import", "editor", {"yaml": YAML("i1")})
        assert taken.status_code == 409 and taken.json()["error"] == "name_taken"
        over = api("post", "/import", "editor", {"yaml": YAML("i1").replace("1m", "2m"), "overwrite": True}).json()
        assert over["definitions"][0]["revision"] == 2 and over["definitions"][0]["definitionVersion"] == 2
        broken = api("post", "/import", "editor", {"yaml": "name: n\nrun:\n  type: nope\n"})
        assert broken.status_code == 400 and broken.json()["error"] == "invalid_yaml"
        first = broken.json()["errors"][0]
        assert (first["line"], first["column"], first["code"]) == (3, 9, "invalid_field")
        assert api("get", "/n", "reader").status_code == 404
        big = api("post", "/import", "editor", {"yaml": f"name: n\n# {'x' * (300 * 1024)}\n"})
        assert big.status_code == 413


def test_the_jobs_list_and_detail_answers_carry_origin_kind_and_definition_version() -> None:
    from qodalis_server_abstractions.jobs import IQdJob, QdJobOptions

    class Code(IQdJob):
        async def execute_async(self, context: Any, cancellation_event: Any) -> None:
            return None

    with jobs_rig(USERS) as r:
        r.jobs.scheduler.register(Code(), QdJobOptions(id="code-job", name="Code job", interval="1h"))
        r.api("post", "", "editor", {"definition": definition("rt")})
        listing = r.client.get(f"{V1}/jobs", headers=r.headers("reader")).json()
        rt = next(j for j in listing if j["id"] == "def:rt")
        assert (rt["origin"], rt["kind"], rt["definitionVersion"]) == ("ui", "command", 1)
        code = next(j for j in listing if j["id"] == "code-job")
        assert code["origin"] == "code" and "kind" not in code
        detail = r.client.get(f"{V1}/jobs/def%3Art", headers=r.headers("reader")).json()
        assert (detail["id"], detail["origin"], detail["kind"], detail["definitionVersion"]) == ("def:rt", "ui", "command", 1)


# -- terminal commands ---------------------------------------------------------------------------------------------------

def test_jobs_list_and_jobs_definitions_list_show_create_update_versions_restore_test_check_import_export_delete() -> None:
    with jobs_rig(USERS) as r:
        def run(line: str, who: str = "root") -> Any:
            return run_command(r.client, r.cli, line, r.tokens[who])

        created = run(f"jobs definitions create --definition {ONE('term')}")
        assert created.exit_code == 0 and "term created." in created.plain
        assert re.search(r"term\s*\|\s*\|\s*command\s*\|\s*ui\s*\|\s*enabled", run("jobs definitions list").plain)
        assert "term" in run("jobs definitions").plain
        shown = json.loads(run("jobs definitions show term --json").plain)
        assert shown["id"] == "def:term" and shown["origin"] == "ui" and shown["revision"] == 1
        assert "interval: 1m" in run("jobs definitions show term --yaml").plain
        assert "term updated (revision 2, version 2)." in run(f"jobs definitions update term --definition {ONE('term', '5m')}").plain
        assert json.loads(run("jobs definitions versions term --json").plain)["total"] == 2
        assert "term restored from version 1 (now version 3)." in run("jobs definitions restore term 1").plain
        tested = run("jobs definitions test term")
        assert tested.exit_code == 0 and re.search(r"\$ echo hi[\s\S]*Test run: completed in \d+ ms", tested.plain)
        assert "1 job(s) read, no problems." in run(f"jobs definitions check --definition {ONE('c')}").plain
        bad = run("""jobs definitions check --definition '{"name":"x","zzz":1}'""")
        assert bad.exit_code == 1 and re.search(r"1:\d+ unknown_key zzz is not a key of a job", bad.plain)
        assert "imp imported (revision 1)." in run(f"jobs definitions import --definition {ONE('imp')}").plain
        assert "name: imp" in run("jobs definitions export imp").plain
        no_yes = run("jobs definitions delete imp")
        assert no_yes.exit_code == 1 and "add --yes" in no_yes.plain
        assert "imp deleted." in run("jobs definitions delete imp --yes").plain
        assert "def:term" in run("jobs list").plain


def test_a_command_with_a_missing_name_or_a_failing_job_exits_1_with_its_message() -> None:
    with jobs_rig(USERS) as r:
        def run(line: str) -> Any:
            return run_command(r.client, r.cli, line, r.tokens["root"])

        assert run("jobs definitions show").exit_code == 1
        assert "job not found" in run("jobs definitions show ghost").plain
        r.client.portal.call(lambda: r.jobs.definitions.create(SYSTEM_JOBS_CALLER, {"definition": definition("boomer", run={"type": "command", "commands": ["boom"]})}))
        failed = run("jobs definitions test boomer")
        assert failed.exit_code == 1 and "Test run: failed" in failed.plain


def test_every_command_needs_its_permission_jobs_read_for_reads_jobs_edit_for_writes_jobs_manage_for_tests() -> None:
    with jobs_rig(USERS) as r:
        r.client.portal.call(lambda: r.jobs.definitions.create(SYSTEM_JOBS_CALLER, {"definition": definition("perm")}))

        def run(who: str, line: str) -> Any:
            return run_command(r.client, r.cli, line, r.tokens[who])

        for line in ["jobs definitions list", "jobs definitions show perm", "jobs definitions versions perm", "jobs definitions export perm", f"jobs definitions check --definition {ONE('a')}"]:
            refused = run("none", line)
            assert refused.status == 403, line
            assert "jobs:read" in refused.body["error"], line
            assert run("reader", line).status == 200, line
        refused_test = run("reader", "jobs definitions test perm")
        assert refused_test.status == 403 and "jobs:manage" in refused_test.body["error"]
        for line in ["jobs definitions delete perm --yes", "jobs definitions restore perm 1", f"jobs definitions create --definition {ONE('b')}",
                     f"jobs definitions update perm --definition {ONE('perm')}", f"jobs definitions import --definition {ONE('c')}"]:
            refused = run("reader", line)
            assert refused.status == 403, line
            assert "jobs:edit" in refused.body["error"], line
        assert run("editor", "jobs definitions test perm").exit_code == 0


# -- MCP tools -----------------------------------------------------------------------------------------------------------

def test_the_mcp_tools_their_permissions_and_what_they_answer() -> None:
    with jobs_rig(USERS, flows=True, mcp=True) as r:
        provider = JobDefinitionsMcpToolProvider(r.jobs.definitions)
        tools = provider.get_tools(McpCallContext())
        assert [[t.name, t.required_permissions[0]] for t in tools] == [
            ["jobs_definitions_list", "jobs:read"], ["jobs_definitions_get", "jobs:read"], ["jobs_definitions_schema", "jobs:read"], ["jobs_definitions_check_yaml", "jobs:read"],
            ["jobs_definitions_save", "jobs:edit"], ["jobs_definitions_delete", "jobs:edit"], ["jobs_definitions_test", "jobs:manage"]]
        assert any(p.name == "jobs-definitions" for p in r.jobs.mcp_providers)
        by = {t.name: t for t in tools}
        ctx = McpCallContext(auth=type("A", (), {"user_id": "u", "user_name": "ann", "permissions": ["jobs:read", "jobs:manage", "jobs:edit", "commands:execute"],
                                                 "can": lambda self, p: p in self.permissions})())

        def call(name: str, args: dict) -> Any:
            return r.client.portal.call(lambda: by[name].call(args, ctx))

        saved = call("jobs_definitions_save", {"definition": definition("m")})
        assert saved.is_error is False and saved.structured["id"] == "def:m" and saved.structured["revision"] == 1
        yaml_saved = call("jobs_definitions_save", {"yaml": YAML("m").replace("1m", "2m")})
        assert yaml_saved.structured["revision"] == 2 and yaml_saved.structured["definitionVersion"] == 2
        assert call("jobs_definitions_save", {"yaml": "name: m\nbogus: 1\n"}).structured["error"] == "invalid_yaml"
        assert call("jobs_definitions_list", {}).structured["total"] == 1
        got = call("jobs_definitions_get", {"name": "m", "yaml": True}).structured
        assert got["name"] == "m" and "interval: 2m" in got["yaml"]
        assert "kinds" in call("jobs_definitions_schema", {}).structured
        assert call("jobs_definitions_check_yaml", {"yaml": YAML("q")}).structured["errors"] == []
        assert call("jobs_definitions_test", {"name": "m"}).structured["status"] == "completed"
        refused = call("jobs_definitions_save", {"definition": definition("n", permissions=["flows:admin"])})
        assert refused.is_error is True and refused.structured["error"] == "permission_escalation"
        assert call("jobs_definitions_delete", {"name": "m"}).is_error is False
        assert call("jobs_definitions_get", {"name": "m"}).is_error is True


def test_a_job_named_test_is_written_with_jobs_edit_like_any_other_only_post_name_test_is_a_test_run() -> None:
    with jobs_rig(USERS) as r:
        api = r.api
        assert api("post", "", "author", {"definition": definition("test")}).status_code == 201
        saved = api("get", "/test", "reader")
        assert saved.status_code == 200
        assert api("put", "/test", "author", {"definition": definition("test"), "expectedRevision": saved.json()["revision"]}).status_code == 200
        assert api("put", "/test", "manager", {"definition": definition("test"), "expectedRevision": 2}).status_code == 403
        assert api("delete", "/test", "manager").status_code == 403
        assert api("delete", "/test", "author").status_code == 204
        # a write method on .../<name>/test is not a test run either: jobs:edit
        assert api("delete", "/x/test", "manager").status_code == 403
