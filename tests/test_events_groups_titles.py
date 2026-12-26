"""Every official group has a title and the source of its plugin, also when the plugin was built with the server's own bus (parity with the Node server)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_flows import CliFlowsBuilder
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_server_abstractions.events import EVENT_GROUP_DECLARATIONS

from .command_helpers import V1


def test_the_shared_list_gives_each_group_a_title():
    for name, declaration in EVENT_GROUP_DECLARATIONS.items():
        assert len(declaration["title"]) > 5, name


def test_get_groups_lists_the_plugin_as_the_source_and_the_title_for_a_plugin_built_with_the_host_bus_too():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    cli.mount_plugin(CliFlowsBuilder().use_memory().set_console_dir(False).set_task_sweep(0).build())
    cli.mount_plugin(CliJobsBuilder().build(event_bus=cli.event_bus))
    with TestClient(cli.app) as client:
        items = client.get(f"{V1}/events/groups?size=100").json()["items"]
    by = {i["group"]: i for i in items}
    assert by["jobs.events"]["source"] == "qodalis-cli-server-plugin-jobs" and by["jobs.events"]["title"] == EVENT_GROUP_DECLARATIONS["jobs.events"]["title"]
    for group in ("flows.triggers", "flows.waits"):
        assert by[group]["source"] == "qodalis-cli-server-plugin-flows" and by[group]["title"] == EVENT_GROUP_DECLARATIONS[group]["title"]
    for item in items:
        assert item["source"] != "core", item["group"]
        assert item.get("title"), item["group"]
