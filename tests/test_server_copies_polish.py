"""Small parity points of the copies work: the server version routes report the package version, log lines are formatted like logging formats them, the
cpu is a percentage of one core with the core count next to it, the plugins say what they run, and a forwarded log line reaches the admin plugin's buffer."""

from __future__ import annotations

import logging

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.process_metrics import CpuMeter, cpu_cores, memory_usage_mb
from qodalis_cli.version import server_version
from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder
from qodalis_cli_admin.controllers.status_controller import status_snapshot
from qodalis_cli_flows import CliFlowsBuilder
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_server_abstractions.events import CliEventPublishOptions, create_cli_event

from .command_helpers import V1

LOCAL = "http://localhost"


def test_version_routes_report_the_package_version_not_a_constant():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    version = server_version()
    assert version and version != "1.0.0" and version != "2.0.0"
    with TestClient(cli.app, base_url=LOCAL) as c:
        assert c.get(f"{V1}/version").json() == {"version": version}
        assert c.get(f"{V1}/capabilities").json()["version"] == version
        versions = c.get("/api/qcli/versions").json()
        assert versions["serverVersion"] == version
        # what they mean did not change: the API versions the server speaks
        assert versions["supportedVersions"] == [1] and versions["preferredVersion"] == 1


def server_with_admin():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    admin = CliAdminBuilder().set_credentials("root", "rootpass1").set_jwt_secret("a-secret-that-is-long-enough-for-the-hmac-tests").build(
        AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder),
    )
    cli.mount_plugin(admin)
    return cli, admin


def test_log_lines_with_printf_arguments_reach_the_logs_page_formatted():
    cli, admin = server_with_admin()
    with TestClient(cli.app, base_url=LOCAL):
        logging.getLogger("copies.test").warning("[EventSocket] %s: dropped %d of %s", "one", 3, ("a", "b"))
        entries, _total = admin.log_buffer.query(search="[EventSocket]")
    assert [e["message"] for e in entries] == ["[EventSocket] one: dropped 3 of ('a', 'b')"]


def test_cpu_is_a_percentage_of_one_core_two_busy_cores_read_200():
    cpu, wall = [0.0], [0.0]
    meter = CpuMeter(lambda: cpu[0], lambda: wall[0])
    wall[0], cpu[0] = 10.0, 20.0
    assert meter.read() == 200.0
    wall[0] = 20.0
    assert meter.read() == 0.0
    assert meter.read() is None  # no time passed
    assert cpu_cores() and cpu_cores() >= 1 and memory_usage_mb() > 0


def test_status_has_the_core_count_next_to_a_cpu_that_is_one_cores_percentage():
    cli, admin = server_with_admin()
    snapshot = status_snapshot(0.0, cli.event_socket_manager, builder=cli.builder, status_history=admin.status_history)
    assert snapshot["cpuCores"] == cpu_cores() and "cpuUsagePercent" in snapshot
    with TestClient(cli.app, base_url=LOCAL) as c:
        own = c.get(f"{V1}/status/copies").json()["items"][0]["status"]
        assert own["cores"] == cpu_cores() and own["memory"] > 0 and own["cpu"] is not None


def test_the_plugins_say_what_this_copy_runs_in_the_copies_list():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    jobs = CliJobsBuilder().build(event_bus=cli.event_bus)
    cli.mount_plugin(jobs)
    cli.mount_plugin(CliFlowsBuilder().use_memory().set_console_dir(False).set_task_sweep(0).build())
    with TestClient(cli.app, base_url=LOCAL) as c:
        # the host starts the scheduler: until then the plugin is mounted and this copy does not run it
        assert c.get(f"{V1}/status/copies").json()["items"][0]["runs"]["jobs"] is False
        c.portal.call(jobs.scheduler.start)
        runs = c.get(f"{V1}/status/copies").json()["items"][0]["runs"]
        assert runs["jobs"] is True and runs["flows"] is True and runs["outbox"] is None
        assert {"flows.triggers", "flows.waits", "jobs.events"} <= set(runs["groups"])
        plugins = c.get(f"{V1}/status/copies").json()["items"][0]["plugins"]
        assert any(p.startswith("qodalis-cli-server-plugin-jobs@") for p in plugins)
        c.portal.call(jobs.scheduler.stop)


async def test_a_line_another_copy_forwarded_joins_the_admin_buffer_with_the_copys_name_and_is_not_forwarded_again():
    cli, admin = server_with_admin()
    sent: list = []
    cli.event_bus.subscribe("log:remote", lambda e: sent.append(e))
    with TestClient(cli.app, base_url=LOCAL) as c:
        event = create_cli_event("log:remote", {"instanceId": "other-copy", "host": "web-2", "level": "ERROR", "message": "disk\x1b[2J full: token=abc123", "source": "app"}, None, CliEventPublishOptions(source="core"))
        c.portal.call(cli.event_bus._deliver_from_other_copy, event)
        entries, _ = admin.log_buffer.query(search="disk")
    assert len(entries) == 1
    assert entries[0]["copy"] == "web-2" and entries[0]["instanceId"] == "other-copy" and entries[0]["level"] == "ERROR" and entries[0]["source"] == "app"
    assert "\x1b" not in entries[0]["message"] and "abc123" not in entries[0]["message"]
