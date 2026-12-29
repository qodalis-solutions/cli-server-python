"""Jobs as YAML: the example files, the reader's error positions, the writer, round trips and the shared YAML core."""

from __future__ import annotations

import os
from typing import Any, Optional

import pytest

from qodalis_server_jobs.definitions.job_yaml import read_job_yaml, write_job_yaml
from qodalis_server_jobs.definitions.model import validate_job
from qodalis_server_abstractions.definitions import needs_quotes, resolve_plain

EXAMPLES = os.path.join(os.path.dirname(__file__), "fixtures", "flows", "flows-examples")
FILES = sorted(f for f in os.listdir(EXAMPLES) if f.endswith(".job.yaml"))


class Flows:
    def check_expression(self, e: str) -> Optional[str]:
        return "unexpected (" if "((" in e else None

    def step_kind(self, step_type: str) -> Optional[dict]:
        if step_type == "messaging.send":
            return {"title": "Send", "available": True, "ports": ["out"], "requiredPermissions": ["messaging:send"], "configSchema": {"type": "object", "properties": {"to": {"type": "string"}}}}
        if step_type == "control.if":
            return {"title": "If", "available": True, "ports": ["true", "false"], "requiredPermissions": [], "configSchema": {}}
        return None

    def check_step_config(self, step_type: str, config: dict) -> list[dict]:
        return []


flows = Flows()


def text_of(name: str) -> str:
    with open(os.path.join(EXAMPLES, name), encoding="utf-8") as f:
        return f.read()


def test_there_are_five_example_files():
    assert FILES == ["daily-hello.job.yaml", "greet.job.yaml", "pack-order.job.yaml", "ping-site.job.yaml", "prune-flow-runs.job.yaml"]


@pytest.mark.parametrize("file", FILES)
def test_an_example_reads_without_problems_and_its_write_is_stable(file):
    first = read_job_yaml(text_of(file), flows)
    assert first["errors"] == [] and len(first["jobs"]) == 1
    written = write_job_yaml([first["jobs"][0]["definition"]])
    second = read_job_yaml(written, flows)
    assert second["errors"] == [] and second["jobs"][0]["definition"] == first["jobs"][0]["definition"]
    assert write_job_yaml([second["jobs"][0]["definition"]]) == written


def test_prune_flow_runs_reads_into_the_definition_of_section_17():
    assert read_job_yaml(text_of("prune-flow-runs.job.yaml"))["jobs"][0]["definition"] == {
        "name": "prune-flow-runs", "title": "Prune old flow runs", "description": "Keeps a month of flow runs.", "schedule": "0 3 * * *", "timeZone": "Europe/Bucharest",
        "permissions": ["commands:execute", "flows:admin"], "run": {"type": "command", "commands": ["flows runs prune --older 30d --yes"]},
        "retry": {"times": 2, "delay": "1m", "strategy": "exponential"}, "timeout": "10m", "notifyOnFailure": True, "group": "maintenance", "tags": ["flows"]}


def test_ping_site_and_daily_hello_read_their_kinds():
    ping = read_job_yaml(text_of("ping-site.job.yaml"))["jobs"][0]["definition"]
    assert ping["interval"] == "15m" and ping["permissions"] == ["http:request"] and ping["timeout"] == "30s" and ping["notifyOnFailure"] is True
    assert ping["run"]["type"] == "http" and ping["run"]["url"] == "https://cli.qodalis.com/" and ping["run"]["expectStatus"] == ["2xx"]
    hello = read_job_yaml(text_of("daily-hello.job.yaml"), flows)["jobs"][0]["definition"]
    assert hello["schedule"] == "0 9 * * *" and hello["permissions"] == ["flows:run"] and hello["group"] == "demo"
    assert hello["run"] == {"type": "flow", "flow": "hello", "input": {"name": "the daily job"}}


def test_the_writer_writes_the_keys_in_the_order_of_section_17_in_snake_case_byte_for_byte():
    yaml = write_job_yaml([{"tags": ["a"], "group": "g", "notifyOnFailure": True, "overlap": "queue", "timeout": "10m", "retry": {"strategy": "fixed", "times": 1, "delay": "5s"},
                            "run": {"continueOnError": True, "commands": ["echo a", "echo b"], "type": "command"}, "permissions": ["commands:execute"], "timeZone": "Europe/Bucharest",
                            "schedule": "0 3 * * *", "enabled": False, "description": "D", "title": "T", "name": "x"}])
    assert yaml == """name: x
title: T
description: D
enabled: false
schedule: 0 3 * * *
time_zone: Europe/Bucharest
permissions: [commands:execute]
run:
  type: command
  commands: [echo a, echo b]
  continue_on_error: true
retry:
  times: 1
  delay: 5s
  strategy: fixed
timeout: 10m
overlap: queue
notify_on_failure: true
group: g
tags: [a]
"""


def test_an_http_job_headers_and_body_keep_their_keys_as_written_a_step_type_keeps_its_settings_under_with():
    yaml = write_job_yaml([
        {"name": "h", "permissions": ["http:request"], "run": {"type": "http", "url": "https://example.com/x", "method": "POST", "headers": {"X-Api-Key": "k", "accept": "a/b"}, "body": '{"a":1}',
                                                              "expectStatus": [200, "3xx"]}},
        {"name": "m", "permissions": ["messaging:send"], "run": {"type": "messaging.send", "with": {"channel": "email", "to": "a@b.c", "replyTo": "x@y.z"}}}])
    assert yaml == """name: h
permissions: [http:request]
run:
  type: http
  method: POST
  url: https://example.com/x
  headers:
    X-Api-Key: k
    accept: a/b
  body: "{\\"a\\":1}"
  expect_status: [200, 3xx]
---
name: m
permissions: [messaging:send]
run:
  type: messaging.send
  with:
    channel: email
    to: a@b.c
    replyTo: x@y.z
"""
    back = read_job_yaml(yaml, flows)
    assert back["errors"] == []
    assert [j["definition"]["run"]["type"] for j in back["jobs"]] == ["http", "messaging.send"]
    assert back["jobs"][1]["definition"]["run"]["with"] == {"channel": "email", "to": "a@b.c", "replyTo": "x@y.z"}
    assert back["jobs"][0]["definition"]["run"]["expectStatus"] == [200, "3xx"]


def test_multi_line_text_becomes_a_literal_block_and_reads_back():
    yaml = write_job_yaml([{"name": "b", "permissions": ["http:request"], "run": {"type": "http", "url": "https://example.com", "method": "POST", "body": "line one\nline two"}}])
    assert "body: |-\n    line one\n    line two" in yaml
    assert read_job_yaml(yaml)["jobs"][0]["definition"]["run"]["body"] == "line one\nline two"


def test_json_text_is_read_like_yaml():
    import json

    read = read_job_yaml(json.dumps({"name": "j", "interval": "30s", "run": {"type": "command", "commands": ["echo x"]}, "notify_on_failure": True}))
    assert read["errors"] == []
    assert read["jobs"][0]["definition"] == {"name": "j", "interval": "30s", "run": {"type": "command", "commands": ["echo x"]}, "notifyOnFailure": True}


def errors(text: str, flows_port: Any = None, defer: bool = False) -> list[str]:
    return [f"{e['line']}:{e['column']} {e['code']}" for e in read_job_yaml(text, flows_port, defer)["errors"]]


def test_an_unknown_key_is_unknown_key_at_the_key():
    assert errors("name: a\nrun:\n  type: command\n  commands: [echo]\nschedlue: \"* * * * *\"\n") == ["5:1 unknown_key"]
    assert errors("name: a\nrun:\n  type: command\n  commands: [echo]\n  url: x\n") == ["5:3 unknown_key"]
    assert errors("name: a\nrun:\n  type: command\n  commands: [echo]\nretry:\n  count: 2\n") == ["6:3 unknown_key"]


def test_a_bad_cron_interval_and_time_zone_point_at_their_values():
    def base(when: str) -> str:
        return f"name: a\n{when}\nrun:\n  type: command\n  commands: [echo]\n"

    assert errors(base('schedule: "61 * * * *"')) == ["2:11 invalid_field"]
    assert errors(base("interval: 5s")) == ["2:11 invalid_field"]
    assert errors(base('schedule: "* * * * *"\ntime_zone: Mars/Base')) == ["3:12 invalid_field"]
    assert errors(base('schedule: "* * * * *"\ninterval: 1m')) == ["3:11 invalid_field"]


def test_a_wrong_type_a_missing_run_a_bad_name():
    assert errors("name: a\nenabled: yes\nrun:\n  type: command\n  commands: [echo]\n") == ["2:10 invalid_field"]
    assert errors("name: a\n") == ["1:1 missing_field"]
    assert errors("name: Not Valid\nrun:\n  type: command\n  commands: [echo]\n") == ["1:7 invalid_field"]
    assert errors("run:\n  type: command\n  commands: [echo]\n") == ["1:1 missing_field"]


def test_http_and_flow_kinds_need_their_permission_a_step_type_needs_flows_and_its_permissions():
    assert errors("name: a\nrun:\n  type: http\n  url: https://x.test\n") == ["1:1 missing_field"]
    assert errors("name: a\nrun:\n  type: flow\n  flow: hello\n", flows) == ["1:1 missing_field"]
    assert errors("name: a\nrun:\n  type: messaging.send\n", flows) == ["1:1 missing_field"]
    no_flows = read_job_yaml("name: a\npermissions: [flows:run]\nrun:\n  type: flow\n  flow: hello\n")
    assert [(e["code"], e["line"], e["column"]) for e in no_flows["errors"]] == [("flows_required", 4, 9)]
    assert errors("name: a\npermissions: [x]\nrun:\n  type: control.if\n", flows) == ["4:9 invalid_field"]


def test_syntax_faults_a_tab_an_alias_an_anchor_a_duplicate_key_a_text_that_is_not_a_map():
    assert read_job_yaml("name: a\nrun: [\n")["errors"][0]["code"] == "yaml_syntax"
    assert errors("name: a\nname: b\nrun: {type: command, commands: [x]}\n") == ["2:1 yaml_duplicate_key"]
    assert errors("name: &x a\nrun: {type: command, commands: [x]}\n") == ["1:7 yaml_unsupported"]
    assert any(e.split(" ")[1].startswith("yaml_") for e in errors("name: a\nrun: *x\n"))
    assert errors("- a\n- b\n") == ["1:1 invalid_type"]


def test_several_jobs_in_one_text_a_fault_in_one_leaves_the_others_read():
    read = read_job_yaml("name: ok\nrun: {type: command, commands: [echo]}\n---\nname: bad\n---\nname: ok2\nrun: {type: command, commands: [echo]}\n")
    assert [j["name"] for j in read["jobs"]] == ["ok", "ok2"]
    assert [f"{e['line']}:{e['code']}" for e in read["errors"]] == ["4:missing_field"]
    assert [j["line"] for j in read["jobs"]] == [1, 6]


def test_a_text_over_256_kb_is_too_large():
    read = read_job_yaml("name: a\n# " + "x" * (256 * 1024) + "\n")
    assert read["errors"][0]["code"] == "too_large" and read["errors"][0]["line"] == 1 and read["errors"][0]["column"] == 1


OK = {"name": "a", "run": {"type": "command", "commands": ["echo"]}}


def codes(d: dict, port: Any = None, defer: bool = False) -> list[str]:
    return [f"{i['code']}:{i['field']}" for i in validate_job(d, port, defer)]


def test_interval_at_least_10s_timeout_at_most_24h_retry_bounds_overlap_tags():
    assert codes({**OK, "interval": "9s"}) == ["invalid_field:interval"]
    assert codes({**OK, "interval": "10s"}) == []
    assert codes({**OK, "timeout": "25h"}) == ["invalid_field:timeout"]
    assert codes({**OK, "timeout": "1d"}) == []
    assert codes({**OK, "retry": {"times": 11, "delay": "x", "strategy": "wild"}}) == ["invalid_field:retry.times", "invalid_field:retry.delay", "invalid_field:retry.strategy"]
    assert codes({**OK, "overlap": "maybe"}) == ["invalid_field:overlap"]
    assert codes({**OK, "tags": "a"}) == ["invalid_field:tags"]


def test_schedule_interval_and_on_event_are_exclusive_a_filter_needs_on_event_and_the_flows_plugin():
    assert codes({**OK, "schedule": "* * * * *", "onEvent": "job:failed"}) == ["invalid_field:onEvent"]
    assert codes({**OK, "filter": "x"}) == ["invalid_field:filter"]
    assert codes({**OK, "onEvent": "job:failed", "filter": 'data.jobId == "x"'}) == ["flows_required:filter"]
    assert codes({**OK, "onEvent": "job:failed", "filter": 'data.jobId == "x"'}, None, True) == []
    assert codes({**OK, "onEvent": "job:failed", "filter": "f(("}, flows) == ["invalid_expression:filter"]
    assert codes({**OK, "onEvent": "user:*"}) == []
    assert codes({**OK, "onEvent": "bad event"}) == ["invalid_field:onEvent"]


def test_the_shared_yaml_core_is_the_one_the_flows_reader_uses():
    assert resolve_plain("0x1F") == ("number", 31)
    assert needs_quotes("2xx") is False
    assert needs_quotes("0 3 * * *") is False
    assert needs_quotes("* * * * *") is True
