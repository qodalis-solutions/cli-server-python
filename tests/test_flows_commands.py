"""The ``flows`` terminal command: every subcommand with --json and as output v2, permissions through the gate and the executor, --yes,
--wait, --input (ported from the Node reference ``flows-commands.test.ts``)."""

from __future__ import annotations

import json
import time
from typing import Any

from qodalis_cli_flows import SYSTEM_CALLER
from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE, CliCaller

from .command_helpers import run_command
from .flows_api_helpers import BOOM, HELLO, WAITER, rig


def cmd(r: Any, line: str, who: str = "root", version: Any = None) -> Any:
    return run_command(r.client, r.cli, line, r.tokens.get(who) if r.tokens else None, version)


def call(r: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
    return r.client.portal.call(lambda: fn(*args, **kwargs))


def test_list_show_validate_steps_json_is_the_service_answer_v2_gives_a_table_or_key_value() -> None:
    with rig() as r:
        r.make("hello")
        s = r.flows.service
        listed = json.loads(cmd(r, "flows list --json").text)
        assert listed == json.loads(json.dumps(call(r, s.list, SYSTEM_CALLER, {"page": 1, "size": 20})))
        assert "hello" in cmd(r, "flows list").text or "hello" in cmd(r, "flows list").plain
        assert json.loads(cmd(r, "flows show hello --json").text) == json.loads(json.dumps(call(r, s.get, SYSTEM_CALLER, "hello")))
        assert "hello" in cmd(r, "flows show hello").plain
        assert json.loads(cmd(r, "flows validate hello --json").text) == {"valid": True, "issues": []}
        assert "valid" in cmd(r, "flows validate hello").text
        assert json.loads(cmd(r, "flows steps --json").text) == json.loads(json.dumps(s.step_catalog(SYSTEM_CALLER)))
        assert "control.if" in cmd(r, "flows steps").plain
        missing = cmd(r, "flows show nope")
        assert missing.exit_code == 1 and "Error: " in missing.text
        assert cmd(r, "flows show").exit_code == 1


def test_stats_blocks_and_text_json_is_the_service_answer_range_a_bad_range_the_permission() -> None:
    users = {"reader": ["commands:execute", "flows:read"], "none": ["commands:execute"]}
    with rig(users) as r:
        r.make("hello")
        r.make("boom", BOOM)
        s = r.flows.service
        call(r, s.wait_for_run, SYSTEM_CALLER, call(r, s.start_run, "hello", {})["runId"])
        call(r, s.wait_for_run, SYSTEM_CALLER, call(r, s.start_run, "boom", {})["runId"])
        answer = json.loads(cmd(r, "flows stats --json", "reader").text)
        assert answer["range"] == "24h" and answer["flows"] == {"total": 2, "enabled": 0}
        assert (answer["runs"]["total"], answer["runs"]["completed"], answer["runs"]["failed"], answer["runs"]["active"]) == (2, 1, 1, 0)
        assert answer == json.loads(json.dumps(call(r, s.stats, SYSTEM_CALLER, {})))
        hour = json.loads(cmd(r, "flows stats --range 1h --json", "reader").text)
        assert hour["range"] == "1h" and hour["bucketSeconds"] == 60

        blocks = cmd(r, "flows stats --range 7d", "reader", 2).body["outputs"]
        entries = {e["key"]: e["value"] for b in blocks if b["type"] == "key-value" for e in b["entries"]}
        expected = {"Flows": "2 (0 enabled)", "Total": "2", "Completed": "1", "Failed": "1", "Timed out": "0", "Cancelled": "0", "Active": "0", "Running": "0", "Waiting": "0",
                    "Queued": "0", "Waiting since": "-", "Runs measured": "2"}
        assert {k: entries[k] for k in expected} == expected
        assert [b["text"] for b in blocks if b["type"] == "heading"] == ["Flows: the last 7d", "Now", "Runs", "Duration", "Top flows", "Failing flows"]
        tables = [b for b in blocks if b["type"] == "table"]
        assert [[c["title"] for c in t["columns"]] for t in tables] == [["Flow", "Runs", "Failed", "Average", "Last run"], ["Flow", "Failed", "Last failed", "Last error"]]
        assert [row[:3] for row in tables[0]["rows"]] == [["boom", 1, 1], ["hello", 1, 0]]
        assert tables[1]["rows"][0][:2] == ["boom", 1]

        text = cmd(r, "flows stats", "reader").plain
        for word in ("Top flows", "Failing flows", "hello", "boom"):
            assert word in text
        bad = cmd(r, "flows stats --range 2h", "reader")
        assert bad.exit_code == 1 and "Error: " in bad.text and "range" in bad.text
        assert cmd(r, "flows stats", "none").status == 403


def test_stats_durations_are_shown_as_ms_or_seconds_with_halves_rounded_up() -> None:
    from qodalis_cli_flows.commands import _ms

    assert [_ms(v) for v in (None, 0, 840, 999, 1000, 1125, 4100, 9995, 10_000, 10_250, 12_349, 61_000)] == ["-", "0 ms", "840 ms", "999 ms", "1.00 s", "1.13 s", "4.10 s", "9.99 s", "10.0 s", "10.3 s", "12.3 s", "61.0 s"]


def test_stats_with_no_runs_zeros_and_no_tables() -> None:
    with rig() as r:
        blocks = cmd(r, "flows stats", version=2).body["outputs"]
        assert [b for b in blocks if b["type"] == "table"] == []
        entries = {e["key"]: e["value"] for b in blocks if b["type"] == "key-value" for e in b["entries"]}
        assert entries["Total"] == "0" and entries["Average"] == "-"
        assert "No runs in the last 24h." in cmd(r, "flows stats").text


def test_output_v2_blocks_a_table_for_lists_key_value_for_a_flow_and_a_run() -> None:
    with rig() as r:
        r.make("hello")
        s = r.flows.service

        def types(line: str) -> list[str]:
            return [o["type"] for o in cmd(r, line, version=2).body["outputs"]]

        assert "table" in types("flows list")
        assert {"heading", "key-value", "table"} <= set(types("flows show hello"))
        run_id = call(r, s.start_run, "hello", {})["runId"]
        call(r, s.wait_for_run, SYSTEM_CALLER, run_id)
        assert "table" in types("flows runs")
        assert {"key-value", "table"} <= set(types(f"flows runs show {run_id}"))
        assert "table" in types("flows steps")
        assert {"heading", "key-value", "table"} <= set(types("flows stats"))


def test_publish_enable_disable_duplicate_delete_each_changes_the_flow_and_delete_needs_yes() -> None:
    with rig() as r:
        r.make("hello", HELLO, publish=False)
        s = r.flows.service
        assert json.loads(cmd(r, "flows publish hello --note first --json").text) == {"version": 1, "issues": []}
        assert '"enabled": true' in cmd(r, "flows enable hello --json").text
        assert call(r, s.get, SYSTEM_CALLER, "hello")["enabled"] is True
        assert cmd(r, "flows disable hello").exit_code == 0
        assert call(r, s.get, SYSTEM_CALLER, "hello")["enabled"] is False
        copy = json.loads(cmd(r, "flows duplicate hello --as hello-copy --json").text)
        assert copy["name"] == "hello-copy"
        refused = cmd(r, "flows delete hello-copy")
        assert refused.exit_code == 1 and "--yes" in refused.text
        assert call(r, s.get, SYSTEM_CALLER, "hello-copy")["name"] == "hello-copy"
        assert cmd(r, "flows delete hello-copy --yes").exit_code == 0
        assert cmd(r, "flows show hello-copy").exit_code == 1
        assert cmd(r, "flows duplicate hello").exit_code == 1


def test_run_queued_wait_on_completed_failed_and_cancelled_input_draft_invalid_input() -> None:
    with rig() as r:
        r.make("hello")
        r.make("boom", BOOM)
        r.make("waiter", WAITER)
        s = r.flows.service
        assert json.loads(cmd(r, "flows run hello --json").text)["runId"]
        done = cmd(r, """flows run hello --input '{"name":"Ana Maria"}' --wait""")
        assert done.exit_code == 0 and "completed" in done.text and "Hello, Ana Maria!" in done.text
        waited = json.loads(cmd(r, """flows run hello --input '{"name":"Bo"}' --wait --json""").text)
        assert waited["status"] == "completed" and waited["output"] == {"greeting": "Hello, Bo!"}
        failed = cmd(r, "flows run boom --wait")
        assert failed.exit_code == 1 and "failed" in failed.text and "no luck" in failed.text
        # cancelled while waiting: `--wait` ends with exit code 1 and the status
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(cmd, r, "flows run waiter --wait")
            run_id = None
            for _ in range(300):
                items = call(r, s.runs, SYSTEM_CALLER, {"flow": "waiter"})["items"]
                if items and call(r, s.run, SYSTEM_CALLER, items[0]["id"])["status"] == "waiting":
                    run_id = items[0]["id"]
                    break
                time.sleep(0.02)
            assert run_id
            call(r, s.cancel, SYSTEM_CALLER, run_id)
            cancelled = pending.result(timeout=10)
        assert cancelled.exit_code == 1 and "cancelled" in cancelled.text
        shown = cmd(r, f"flows runs show {run_id}")
        assert shown.exit_code == 0 and "cancelled" in shown.plain
        bad = cmd(r, "flows run hello --input {nope")
        assert bad.exit_code == 1 and "--input" in bad.text
        # a draft that is not published
        r.make("draft-only", HELLO, publish=False)
        assert cmd(r, "flows run draft-only").exit_code == 1
        draft = cmd(r, "flows run draft-only --draft --wait")
        assert draft.exit_code == 0 and "completed" in draft.text


def test_runs_list_with_filters_and_paging_show_with_steps_cancel_retry_prune_needs_yes_and_a_duration() -> None:
    with rig() as r:
        r.make("hello")
        r.make("boom", BOOM)
        s = r.flows.service
        for _ in range(3):
            call(r, s.wait_for_run, SYSTEM_CALLER, call(r, s.start_run, "hello", {})["runId"])
        failed_id = call(r, s.start_run, "boom", {})["runId"]
        call(r, s.wait_for_run, SYSTEM_CALLER, failed_id)
        all_ = json.loads(cmd(r, "flows runs --json").text)
        assert all_["total"] == 4
        assert all_ == json.loads(json.dumps(call(r, s.runs, SYSTEM_CALLER, {"page": 1, "size": 20})))
        page = json.loads(cmd(r, "flows runs --json --take 2 --skip 2").text)
        assert (len(page["items"]), page["total"]) == (2, 4)
        assert json.loads(cmd(r, "flows runs list --status failed --json").text)["total"] == 1
        assert json.loads(cmd(r, "flows runs --flow boom --json").text)["items"][0]["id"] == failed_id
        shown = json.loads(cmd(r, f"flows runs show {failed_id} --json").text)
        assert shown["id"] == failed_id and shown["status"] == "failed" and len(shown["steps"]) > 0
        assert cmd(r, f"flows runs retry {failed_id}").exit_code == 0
        assert cmd(r, f"flows runs cancel {failed_id}").exit_code in (0, 1)
        assert cmd(r, "flows runs show nope").exit_code == 1
        assert "--yes" in cmd(r, "flows runs prune --older 1d").text
        assert "--older" in cmd(r, "flows runs prune --older soon --yes").text
        assert '"removed": 0' in cmd(r, "flows runs prune --older 1d --yes --json").text


def test_permissions_refused_through_the_gate_and_through_the_executor_for_a_caller_without_them() -> None:
    users = {"none": ["commands:execute"], "reader": ["commands:execute", "flows:read"], "editor": ["commands:execute", "flows:read", "flows:edit"],
             "publisher": ["commands:execute", "flows:publish"], "runner": ["commands:execute", "flows:run"], "admin": ["commands:execute", "flows:admin"]}
    with rig(users) as r:
        r.make("hello")
        matrix = [
            ("flows list", "reader", ["none", "runner"]), ("flows show hello", "reader", ["none"]), ("flows validate hello", "reader", ["none"]),
            ("flows steps", "reader", ["none"]), ("flows duplicate hello --as other", "editor", ["reader"]), ("flows publish hello", "publisher", ["reader", "editor"]),
            ("flows enable hello", "publisher", ["reader"]), ("flows disable hello", "publisher", ["reader"]), ("flows run hello", "runner", ["reader", "editor"]),
            ("flows runs retry x", "runner", ["reader"]), ("flows runs cancel x", "runner", ["reader"]), ("flows runs prune --older 1d --yes", "admin", ["runner", "editor"]),
            ("flows delete other --yes", "editor", ["reader", "publisher"]),
        ]
        for line, holder, others in matrix:
            for other in others:
                assert (line, other, cmd(r, line, other).status) == (line, other, 403)
            assert (line, holder, cmd(r, line, holder).status) == (line, holder, 200)
        # the bare `flows runs` list: the service refuses a caller without flows:read
        bare = cmd(r, "flows runs", "none")
        assert (bare.status, bare.exit_code) == (200, 1) and "flows:read" in bare.text
        # the executor sees the same permissions, with the caller's
        executor = r.cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)
        denied = call(r, executor.execute, "flows publish hello", CliCaller(user_id="u", user_name="u", permissions=["commands:execute", "flows:read"]))
        assert denied.exit_code == 1 and "permission_denied: flows:publish" in json.dumps([o if isinstance(o, dict) else o.model_dump() for o in denied.outputs])
        allowed = call(r, executor.execute, "flows list --json", CliCaller(user_id="u", user_name="u", permissions=["commands:execute", "flows:read"]))
        assert allowed.exit_code == 0


def test_commands_executor_round_trip_quotes_and_json_with_spaces_survive_the_parser() -> None:
    with rig() as r:
        r.make("hello")
        r.make("nightly")
        executor = r.cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)
        caller = CliCaller(user_id="u", user_name="u", permissions=["*"])
        ran = call(r, executor.execute, """flows run hello --input '{"name":"Ana Maria"}' --wait""", caller)
        assert ran.exit_code == 0 and "Hello, Ana Maria!" in json.dumps([o if isinstance(o, dict) else o.model_dump() for o in ran.outputs])
        refused = call(r, executor.execute, "flows delete nightly", caller)
        assert refused.exit_code == 1
        assert call(r, r.flows.service.get, SYSTEM_CALLER, "nightly")["name"] == "nightly"
        assert call(r, executor.execute, "flows delete nightly --yes", caller).exit_code == 0
        assert cmd(r, "flows show nightly").exit_code == 1


YAML = "name: shout\ntitle: Shout\ntrigger:\n  type: manual\nsteps:\n  - id: a\n    type: set\n    values: {n: 1}\n  - id: done\n    type: end\n"


def test_check_prints_line_column_code_message_and_exits_1_on_problems_json_is_the_api_answer() -> None:
    with rig() as r:
        s = r.flows.service
        ok = cmd(r, f"flows check --definition '{YAML}'")
        assert ok.exit_code == 0 and "shout" in ok.text
        bad = cmd(r, "flows check --definition 'name: x\ntrigger:\n  type: manual\n  foo: 1\nsteps:\n  - id: a\n    type: end'")
        assert bad.exit_code == 1 and "4:3 unknown_key " in bad.text
        as_json = json.loads(cmd(r, f"flows check --definition '{YAML}' --json").text)
        assert as_json == json.loads(json.dumps(call(r, s.yaml_check, SYSTEM_CALLER, {"yaml": YAML})))
        assert call(r, s.list, SYSTEM_CALLER, {})["total"] == 0


def test_import_export_and_show_yaml_a_round_trip_overwrite_problems_print_and_import_nothing() -> None:
    with rig() as r:
        s = r.flows.service
        imported = cmd(r, f"flows import --definition '{YAML}'")
        assert imported.exit_code == 0 and "shout created" in imported.text
        flow = call(r, s.get, SYSTEM_CALLER, "shout")
        assert flow["title"] == "Shout" and flow["enabled"] is False
        exported = cmd(r, "flows export shout")
        assert exported.exit_code == 0
        assert exported.text == call(r, s.to_yaml, SYSTEM_CALLER, {"ids": ["shout"]})["yaml"].rstrip("\n")
        assert json.loads(cmd(r, "flows export shout --json").text) == call(r, s.to_yaml, SYSTEM_CALLER, {"ids": ["shout"]})
        assert cmd(r, "flows show shout --yaml").text == exported.text
        assert cmd(r, f"flows import --definition '{YAML}'").exit_code == 1
        assert '"created": false' in cmd(r, f"flows import --definition '{YAML}' --overwrite --json").text
        bad = cmd(r, "flows import --definition 'name: y\ntrigger: manual'")
        assert bad.exit_code == 1 and "2:10 invalid_type" in bad.text
        assert cmd(r, "flows show y").exit_code == 1


def test_yaml_commands_permissions_check_and_export_need_flows_read_import_flows_edit() -> None:
    users = {"reader": ["commands:execute", "flows:read"], "editor": ["commands:execute", "flows:edit"], "none": ["commands:execute"]}
    with rig(users) as r:
        assert cmd(r, f"flows check --definition '{YAML}'", "none").status == 403
        assert cmd(r, f"flows check --definition '{YAML}'", "reader").status == 200
        assert cmd(r, "flows export x", "none").status == 403
        assert cmd(r, f"flows import --definition '{YAML}'", "reader").status == 403
        assert cmd(r, f"flows import --definition '{YAML}'", "editor").status == 200


def test_run_debug_pauses_run_show_says_what_it_waits_for_trace_prints_the_steps_and_debug_answers_the_pause() -> None:
    with rig() as r:
        r.make("hello")
        s = r.flows.service
        started = json.loads(cmd(r, """flows run hello --input '{"name":"Ana"}' --debug --pause first --mock set=out --json""").text)
        run_id = started["runId"]
        paused = None
        for _ in range(300):
            paused = call(r, s.run, SYSTEM_CALLER, run_id)
            if paused["status"] == "waiting":
                break
            time.sleep(0.02)
        assert paused["status"] == "waiting" and paused["waitingFor"]["kind"] == "debugger" and paused["debug"] is True
        shown = cmd(r, f"flows run show {run_id}")
        assert shown.exit_code == 0 and "(debug)" in shown.text and "waiting for the debugger at set" in shown.text and "paused before set" in shown.text
        assert json.loads(cmd(r, f"flows run show {run_id} --json").text)["waitingFor"]["kind"] == "debugger"
        listed = cmd(r, "flows runs --waiting-for debugger")
        assert listed.exit_code == 0 and "debugger" in listed.plain and "(debug)" in listed.plain
        assert json.loads(cmd(r, "flows runs --debug --json").text)["total"] == 1
        assert cmd(r, f"flows run debug {run_id} dance").exit_code == 1
        assert cmd(r, f"flows run debug {run_id}").exit_code == 1
        answered = cmd(r, f"flows run debug {run_id} continue --break '' --json")
        assert answered.exit_code == 0 and json.loads(answered.text) == {"runId": run_id, "action": "continue"}
        for _ in range(300):
            if call(r, s.run, SYSTEM_CALLER, run_id)["status"] == "completed":
                break
            time.sleep(0.02)
        trace = cmd(r, f"flows run trace {run_id}")
        assert trace.exit_code == 0 and "set (visit 1)" in trace.plain and "mocked: the step was not executed" in trace.plain and "started" in trace.plain
        only = json.loads(cmd(r, f"flows run trace {run_id} --step set --json").text)
        assert [x["nodeId"] for x in only] == ["set"] and only[0]["trace"]["events"][0]["what"] == "started"
        plain_run = json.loads(cmd(r, "flows run hello --wait --json").text)
        warn = cmd(r, f"flows run trace {plain_run['id']}")
        assert "not a debug run" in warn.plain
        bad = cmd(r, "flows run hello --debug --mock set")
        assert bad.exit_code == 1 and "--mock" in bad.text
        assert cmd(r, "flows run hello --pause first").exit_code == 1
